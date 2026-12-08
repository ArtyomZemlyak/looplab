"""Lane 10 acceptance against the public adapter interfaces and archived evidence."""

from collections.abc import Callable, Iterable
from dataclasses import replace
from hashlib import sha256
from importlib.metadata import EntryPoint, EntryPoints
import json
from pathlib import Path
import sys
from types import ModuleType

import pytest

from looplab_v2.compat_v1.shadow_compare import (
    Arm, ArmObservation, CommandArm, ComputeRecord, Gate0Case, PairedObservation,
    compare_gate0, run_gate0, sidecar_cases,
)
from looplab_v2.compat_v1.upcaster import LegacyImportError, MISCLASSIFICATION, upcast_run
from looplab_v2.core.ports import AuthorityView
from looplab_v2.port_test.builtin_fixtures import FixtureWorkspace
from looplab_v2.port_test.contracts import ContractFixtures
from looplab_v2.port_test.fault_drivers import (
    CrashBeforeAck, FaultAdapter, LostReply, RateLimited, SerializationConflict,
    crash_before_ack, lost_reply, rate_limit, readback_mismatch, serialization_conflict, tamper_artifact,
)
from looplab_v2.port_test import runner
from looplab_v2.port_test.runner import main, run_port_tests
from looplab_v2.protocol import dto as d
from looplab_v2.protocol.errors import ErrorCode as E, ProtocolError
from tests_v2.conftest import Agent, Allocator, Artifacts, Authority, Blades, Compute, Isolation, Waves


class MemoryKnowledge:
    def __init__(self) -> None:
        self.watermarks = {}
        self.entities = {}

    def capabilities(self) -> dict[str, bool]:
        return {"projection": True}

    def watermark(self, namespace_id: str) -> d.ProjectionWatermark:
        return self.watermarks.get(namespace_id, d.ProjectionWatermark(namespace_id))

    def apply(self, batch: d.ProjectionBatch, expected: d.ProjectionWatermark) -> d.ProjectionReceipt:
        if self.watermark(batch.namespace_id) != expected or (
            batch.watermark.last_authority_seq < expected.last_authority_seq
        ):
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Stale watermark")
        for event in batch.events:
            if "entity" in event.payload:
                row = event.payload["entity"]
                self.entities[batch.namespace_id, row["entity_id"]] = row
        self.watermarks[batch.namespace_id] = batch.watermark
        return d.ProjectionReceipt(batch.watermark, len(batch.events))

    def query(self, query: d.GraphQuery, access: d.AccessContext) -> d.GraphPage:
        if query.namespace_id != access.namespace_id:
            raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Namespace denied")
        items = tuple(
            row for (namespace, _), row in self.entities.items()
            if namespace == query.namespace_id and row["entity_id"] == query.entity_id
            and set(query.domain_ids).issubset(row["domain_ids"])
            and (access.role == "owner" or not row["private"])
        )
        return d.GraphPage(entities=items)

    def search(self, query: d.RetrievalQuery, access: d.AccessContext) -> d.RetrievalPage:
        rows = self.query(d.GraphQuery(query.namespace_id, "port-test-concept"), access).entities
        matches = tuple(row for row in rows if query.text == row["alias"])
        return d.RetrievalPage(matches[:query.limit])


def _knowledge_events(namespace: str) -> tuple[d.AuthorityEvent, ...]:
    return (d.AuthorityEvent("concept", namespace, "concept.created", "owner", {
        "entity": {"entity_id": "port-test-concept", "domain_ids": ("search", "embeddings"),
                   "private": True, "alias": "port-test-private-alias"},
    }, seq=2),)


class MemorySync:
    def __init__(self) -> None:
        self.rows = {}
        self.receipts = {}

    def capabilities(self) -> dict[str, bool]:
        return {"pull": True, "push": True}

    def push(self, batch: d.EditorialBatch, key: d.ActionKey) -> d.SyncReceipt:
        if key in self.receipts:
            return self.receipts[key]
        results, conflicts = [], []
        for intent in batch.intents:
            live = self.rows.get(intent.target)
            base = (live.version, live.digest) if live else (None, None)
            if (intent.base_version, intent.base_digest) != base:
                conflicts.append(intent.target)
                continue
            row = d.RemoteRevision(intent.target, key.action_id, sha256(intent.content.encode()).hexdigest(),
                                   intent.content)
            self.rows[intent.target] = row
            results.append(row)
        receipt = self.receipts[key] = d.SyncReceipt(tuple(results), tuple(conflicts))
        return receipt

    def readback(self, target: d.PublicationTarget) -> d.RemoteRevision:
        return self.rows[target]

    def pull(self, cursor: d.SyncCursor | None, limit: int, access: d.AccessContext) -> d.ChangePage:
        return d.ChangePage(tuple(row for row in self.rows.values()
                                  if row.target.namespace_id == access.namespace_id)[:limit])


class MemoryArtifacts(Artifacts):
    def put(self, spec: d.BlobPut, chunks: Iterable[bytes], access: d.AccessContext) -> d.ArtifactReceipt:
        data = b"".join(chunks)
        if spec.expected_sha256 not in (None, sha256(data).hexdigest()):
            raise ProtocolError(E.INVALID_REQUEST, "Digest mismatch")
        return super().put(spec, (data,), access)

    def materialize(
        self, ref: d.ArtifactRef, target: d.MaterializationTarget, access: d.AccessContext,
    ) -> d.MaterializationReceipt:
        destination = Path(target.path)
        destination.write_bytes(self.blobs[access.namespace_id, ref])
        destination.chmod(0o400)
        return d.MaterializationReceipt(ref, target, True)


class MemoryAllocator(Allocator):
    def reserve(self, plan: d.AllocationPlan, key: d.ActionKey) -> d.ReservationReceipt:
        if key not in self.reservations and any(
            receipt.ref not in self.released and set(receipt.plan.resource_ids) & set(plan.resource_ids)
            for receipt in self.reservations.values()
        ):
            raise ProtocolError(E.RESOURCE_BUSY, "Occupied resources")
        return super().reserve(plan, key)

    def release(self, ref: d.ReservationRef, proof: d.ReleaseProof) -> d.ReleaseReceipt:
        if proof.tree_terminated == proof.never_spawned:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "Termination not confirmed")
        return super().release(ref, proof)


class MemoryIsolation(Isolation):
    def __init__(self) -> None:
        super().__init__()
        self.nonces = {}

    def prepare(self, plan: d.BoundaryPlan, key: d.ActionKey) -> d.BoundaryReceipt:
        if set(plan.request.required_capabilities) - set(self.supported.capabilities):
            raise ProtocolError(E.ISOLATION_UNENFORCEABLE, "Capabilities unavailable")
        receipt = super().prepare(plan, key)
        self.nonces[receipt.ref] = receipt.nonce
        return receipt

    def attest(self, boundary: d.BoundaryRef, nonce: str) -> d.IsolationAttestation:
        if self.nonces.get(boundary) != nonce:
            raise ProtocolError(E.ISOLATION_UNENFORCEABLE, "Invalid challenge")
        return super().attest(boundary, nonce)


class MemoryWaves(Waves):
    def __init__(self, agent: Agent) -> None:
        super().__init__(agent)
        self.orders = {}

    def dispatch(self, order: d.WaveOrder, key: d.ActionKey) -> d.WaveRef:
        if not 0 < order.quorum <= len(order.invocations):
            raise ProtocolError(E.INVALID_REQUEST, "Unachievable quorum")
        if key not in self.orders:
            self.orders[key] = super().dispatch(order, key)
        return self.orders[key]


class MemorySink:
    def __init__(self) -> None:
        self.receipts = {}
        self.effects = []

    def deliver(self, batch: d.DeliveryBatch, key: d.ActionKey) -> d.DeliveryReceipt:
        if key in self.receipts:
            first, receipt = self.receipts[key]
            if first != batch:
                raise ProtocolError(E.IDEMPOTENCY_PAYLOAD_MISMATCH, "Changed delivery")
            return receipt
        receipt = d.DeliveryReceipt(batch.cursor, len(batch.events))
        self.effects.extend(batch.events)
        self.receipts[key] = batch, receipt
        return receipt


class MemoryPublisher:
    def __init__(self) -> None:
        self.targets = {}
        self.receipts = {}

    def publish(self, plan: d.ApprovedPublication, key: d.ActionKey) -> d.PublicationReceipt:
        if not plan.approval_ref:
            raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Missing approval")
        if key in self.receipts:
            return self.receipts[key]
        live = self.targets.get(plan.target)
        if plan.base_version != (live.version if live else None):
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Stale base version")
        receipt = d.PublicationReceipt(plan.target, key.action_id, plan.content_ref.sha256)
        self.receipts[key] = self.targets[plan.target] = receipt
        return receipt

    def readback(self, target: d.PublicationTarget) -> d.ReadbackReceipt:
        receipt = self.targets[target]
        return d.ReadbackReceipt(target, receipt.version, receipt.digest, True)


class MemoryBlades(Blades):
    def install(self, bundle: d.VerifiedBundle, actor: d.OwnerGrant) -> d.BladeRevision:
        if actor.access.role != "owner":
            raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Missing owner grant")
        manifest = bundle.manifest
        selection = d.BladeSelection(manifest.blade_id, manifest.version)
        prior = self.manifests.get(selection)
        if prior is not None and prior != manifest:
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Version already pinned")
        return super().install(bundle, actor)


@pytest.mark.parametrize("port", ("authority", "knowledge", "artifact", "compute",
                                  "isolation", "agent", "delivery", "blades"))
def test_all_eight_port_families(port: str) -> None:
    agent = Agent()
    store = MemoryArtifacts()
    sink = MemorySink()
    classes = {
        "authority": Authority(),
        "knowledge": (MemoryKnowledge(), MemorySync()),
        "artifact": store,
        "compute": {"ComputeBackend": Compute(), "ResourceAllocator": MemoryAllocator()},
        "isolation": MemoryIsolation(),
        "agent": (agent, MemoryWaves(agent)),
        "delivery": (sink, MemoryPublisher()),
        "blades": MemoryBlades(),
    }

    def corrupt(ref: d.ArtifactRef, access: d.AccessContext) -> None:
        store.blobs[access.namespace_id, ref] = b"X" * len(store.blobs[access.namespace_id, ref])

    fixtures = ContractFixtures(knowledge_events=_knowledge_events, corrupt_blob=corrupt,
                                resources=d.ResourceSpec(exclusive=True))
    report = run_port_tests(port, classes[port], fixtures=fixtures, namespace="lane-10")
    assert report.passed, report.summary
    assert {case.status for case in report.cases} == {"pass"}
    if port == "delivery":
        assert len(sink.effects) == 1


def test_protocol_surface_and_optional_checks_are_reported() -> None:
    missing = run_port_tests("delivery", {"EventSink": MemorySink()}, namespace="lane-10")
    assert not missing.passed
    assert missing.cases[-1].component == "Publisher"
    assert "Missing publish, readback" in missing.summary
    optional = run_port_tests("ArtifactStore", MemoryArtifacts(), namespace="lane-10")
    assert not optional.passed and optional.verdict == "INCOMPLETE"
    assert optional.cases[-1].status == "skip"
    assert "Supply corrupt_blob fixture" in optional.summary
    pair = run_port_tests("KnowledgeStore+KnowledgeSync", (MemoryKnowledge(), MemorySync()), namespace="lane-10")
    assert pair.verdict == "INCOMPLETE" and pair.port == "knowledge"
    with pytest.raises(ValueError, match="Unknown port"):
        run_port_tests("nonexistent", object())


def test_cli_runner_factory_and_status(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    module = ModuleType("test_port_factory")
    module.good = Authority
    module.bad = object
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert main(["authority", "test_port_factory:good", "--namespace", "lane-10"]) == 0
    assert "authority: PASS (2 pass, 0 fail, 0 skip)" in capsys.readouterr().out
    assert main(["AuthorityStore", "test_port_factory:bad"]) == 1
    assert "protocol surface" in capsys.readouterr().out
    with pytest.raises(SystemExit) as caught:
        main(["authority", "test_port_factory:absent"])
    assert caught.value.code == 2


@pytest.mark.parametrize(("port", "adapter"), (
    ("authority", "sqlite"), ("authority", "postgres"), ("knowledge", "sqlite"),
    ("knowledge_sync", "markdown"), ("artifacts", "local-cas"), ("compute", "local"),
    ("allocator", "gang"), ("isolation", "profiles"), ("agents", "exec"),
    ("waves", "pool"), ("delivery", "mlflow"), ("delivery", "outbox"), ("blades", "sqlite"),
))
def test_cli_runs_builtins_with_disposable_fixtures(
    port: str, adapter: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from looplab_v2.clients.cli import main as ll

    def no_plugins(**_filters: object) -> EntryPoints:
        pytest.fail("Built-in name looked up an external plugin")

    monkeypatch.setattr(runner.metadata, "entry_points", no_plugins)
    if adapter == "postgres":
        monkeypatch.delenv("LOOPLAB_PORT_TEST_POSTGRES_DSN", raising=False)
    assert ll(["port-test", port, adapter]) == 0
    output = capsys.readouterr().out
    assert "PASS" in output and "0 fail, 0 skip" in output
    if adapter == "postgres":
        assert "offline DBAPI model" in output


def test_cli_loads_only_requested_port_entry_point_and_refuses_ambiguity(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    module = ModuleType("test_installed_port_factory")
    module.adapter = MemorySync
    monkeypatch.setitem(sys.modules, module.__name__, module)
    selected = EntryPoint("wiki", f"{module.__name__}:adapter", "looplab_v2.knowledge_sync")
    ignored = EntryPoint("other", "unavailable_package:factory", selected.group)
    entries = [selected, ignored]
    monkeypatch.setattr(runner.metadata, "entry_points", lambda **filters: EntryPoints(entries).select(**filters))

    assert main(["knowledge_sync", "wiki"]) == 0
    assert "KnowledgeSync: PASS" in capsys.readouterr().out
    assert main(["knowledge", "wiki"]) == 0
    assert "KnowledgeSync: PASS" in capsys.readouterr().out
    entries.append(EntryPoint("wiki", "another_unavailable_package:factory", selected.group))
    with pytest.raises(SystemExit) as caught:
        main(["knowledge_sync", "wiki"])
    assert caught.value.code == 2
    assert "Expected one entry point" in capsys.readouterr().err


def test_builtin_workspace_is_removed_on_factory_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from looplab_v2.port_test.builtin_fixtures import BuiltinFactory

    created = []

    def fail(work: FixtureWorkspace) -> None:
        work.root.joinpath("partial").write_bytes(b"fixture")
        created.append(work.root)
        raise ValueError("fixture preparation failed")

    monkeypatch.setitem(runner.BUILTIN_ADAPTER_FACTORIES, ("authority", "broken"),
                        BuiltinFactory("AuthorityStore", fail))
    with pytest.raises(ValueError, match="fixture preparation failed"):
        runner.run_adapter_tests("authority", "broken")
    assert len(created) == 1 and not created[0].exists()


def test_fault_scheduling_distinguishes_precommit_from_lost_reply_and_crash() -> None:
    class ExternalEffects:
        def __init__(self) -> None:
            self.effects = 0

        def write(self) -> int:
            self.effects += 1
            return self.effects

    live = ExternalEffects()
    proxy = FaultAdapter(live, serialization_conflict("write"), rate_limit("write", retry_after_s=2),
                         lost_reply("write"), crash_before_ack("write"))
    with pytest.raises(SerializationConflict) as conflict:
        proxy.write()
    assert conflict.value.sqlstate == "40001"
    with pytest.raises(RateLimited) as throttle:
        proxy.write()
    assert (throttle.value.status_code, throttle.value.retry_after_s, live.effects) == (429, 2, 0)
    with pytest.raises(LostReply):
        proxy.write()
    assert live.effects == 1
    with pytest.raises(CrashBeforeAck):
        proxy.write()
    assert live.effects == 2
    assert proxy.write() == 3 and not proxy.pending


def test_lost_reply_suite_catches_missing_durable_authority_receipt() -> None:
    class MissingReceipt(Authority):
        def get_receipt(self, key: d.CommandKey) -> d.CommandReceipt | None:
            return None

    report = run_port_tests("authority", MissingReceipt(), namespace="lane-10")
    assert not report.passed
    assert "committed command was not replayed" in report.summary


def test_serialization_retry_reruns_transaction_callback() -> None:
    class RetryingAuthority(Authority):
        def transact(
            self, scopes: d.LockScope, apply: Callable[[AuthorityView, d.AuthorityTime], d.CommitPlan],
        ) -> d.CommitReceipt:
            try:
                return super().transact(scopes, apply)
            except SerializationConflict:
                return super().transact(scopes, apply)

    fixtures = ContractFixtures(retry_serialization=True)
    report = run_port_tests("authority", RetryingAuthority(), fixtures=fixtures, namespace="lane-10")
    assert report.passed, report.summary
    report = run_port_tests("authority", Authority(), fixtures=fixtures, namespace="lane-10")
    assert not report.passed and "SerializationConflict" in report.summary


def test_fault_suite_catches_corrupt_stream_and_readback_mismatch() -> None:
    store = MemoryArtifacts()
    faults = FaultAdapter(store, tamper_artifact())
    report = run_port_tests("artifact", faults, namespace="lane-10")
    assert not report.passed and "Readback digest differs from the CAS address" in report.summary
    assert not faults.pending
    faulted_pub = FaultAdapter(MemoryPublisher(), readback_mismatch())
    report = run_port_tests("Publisher", faulted_pub, namespace="lane-10")
    assert not report.passed and "Readback failed to confirm published bytes" in report.summary
    assert not faulted_pub.pending
    faulted_sync = FaultAdapter(MemorySync(), readback_mismatch())
    report = run_port_tests("KnowledgeSync", faulted_sync, namespace="lane-10")
    assert not report.passed and "Pushed revision failed readback" in report.summary


def test_backing_blob_corruption_catches_metadata_only_verifier() -> None:
    class MetadataOnly(MemoryArtifacts):
        def verify(self, ref: d.ArtifactRef, access: d.AccessContext) -> d.ArtifactReceipt:
            metadata = self.stat(ref, access)
            return d.ArtifactReceipt(ref, metadata.size_bytes, True)

    store = MetadataOnly()

    def corrupt(ref: d.ArtifactRef, access: d.AccessContext) -> None:
        store.blobs[access.namespace_id, ref] = b"X" * len(store.blobs[access.namespace_id, ref])

    fixtures = ContractFixtures(corrupt_blob=corrupt)
    report = run_port_tests("artifact", store, fixtures=fixtures, namespace="lane-10")
    assert not report.passed and "attested corrupted backing bytes" in report.summary


def test_fault_recovery_detects_duplicate_launch_and_duplicate_delivery() -> None:
    class DuplicateLaunch(Compute):
        def launch(self, grant: d.ExecutionGrant) -> d.LaunchReceipt:
            self.launches.clear()
            self.counter = getattr(self, "counter", 0) + 1
            prior = super().launch(grant)
            receipt = replace(prior, ref=replace(prior.ref, native_id=str(self.counter)))
            self.launches[grant.invocation_key] = receipt
            return receipt

    class DuplicateSink(MemorySink):
        def deliver(self, batch: d.DeliveryBatch, key: d.ActionKey) -> d.DeliveryReceipt:
            self.receipts.clear()
            receipt = super().deliver(batch, key)
            return replace(receipt, delivered=len(self.effects))

    launch = run_port_tests("ComputeBackend", DuplicateLaunch(), namespace="lane-10")
    assert not launch.passed and "launched a second execution" in launch.summary
    delivery = run_port_tests("EventSink", DuplicateSink(), namespace="lane-10")
    assert not delivery.passed and "invalid count" in delivery.summary


def test_pending_delivery_can_settle_through_a_fixture_drain() -> None:
    class QueuedSink(MemorySink):
        def __init__(self) -> None:
            super().__init__()
            self.queued = {}
            self.accepted = set()

        def deliver(self, batch: d.DeliveryBatch, key: d.ActionKey) -> d.DeliveryReceipt:
            if self.queued.setdefault(key, batch) != batch:
                raise ProtocolError(E.IDEMPOTENCY_PAYLOAD_MISMATCH, "Changed delivery")
            return super().deliver(batch, key) if key in self.accepted else d.DeliveryReceipt(d.Cursor(), 0)

        def drain(self) -> None:
            self.accepted.update(self.queued)

    sink = QueuedSink()
    fixtures = ContractFixtures(drain_delivery=sink.drain)
    report = run_port_tests("EventSink", sink, fixtures=fixtures, namespace="lane-10")
    assert report.passed, report.summary
    assert len(sink.effects) == 1


def _write_archive(directory: Path, rows: Iterable[tuple[str, d.JSONMap]]) -> Path:
    raw = "".join(json.dumps({"v": 1, "seq": index, "type": kind, "ts": 1_800_000_000 + index,
                              "data": data}) + "\n" for index, (kind, data) in enumerate(rows))
    event_file = directory / "events.jsonl"
    event_file.write_text(raw, encoding="utf-8")
    return event_file


def test_v1_archive_preserves_abort_and_corroborated_annotation_read_only(tmp_path: Path) -> None:
    _write_archive(tmp_path, (
        ("run_started", {"run_uid": "original-run", "task_id": "retrieval"}),
        ("run_abort", {"reason": "finalized"}),
        ("report_generated", {"trigger": "finish", "content": "Summary from v1"}),
        ("run_finished", {"reason": "aborted", "after_seq": 2}),
    ))
    (tmp_path / "task.snapshot.json").write_text('{"goal":"retrieval"}', encoding="utf-8")
    (tmp_path / "config.snapshot.json").write_text('{"seed":7}', encoding="utf-8")
    before = {item.name: (item.read_bytes(), item.stat().st_mtime_ns) for item in tmp_path.iterdir()}

    result = upcast_run(tmp_path)
    assert result.study.study_id == "legacy-v1:original-run"
    assert result.projection.studies[0].state == d.StudyState.ABORTED
    assert result.recorded_outcome == "aborted"
    assert result.historical_annotation.code == MISCLASSIFICATION
    assert result.historical_annotation.evidence_sequences == (1, 2, 3)
    assert result.events[-1].payload["data"]["reason"] == "aborted"
    assert result.events[-1].event_type == "legacy.v1.run_finished"
    assert result.events[-1].visibility_class == "restricted"
    assert result.events[-1].payload["seq"] == 3
    assert result.projection.cursor == d.Cursor(4)
    assert result.source_sha256 == sha256(before["events.jsonl"][0]).hexdigest()
    assert {row.name: row.data for row in result.sidecars} == {
        "task.snapshot.json": {"goal": "retrieval"}, "config.snapshot.json": {"seed": 7},
    }
    assert d.canonical_json(upcast_run(tmp_path)) == d.canonical_json(result)
    assert {item.name: (item.read_bytes(), item.stat().st_mtime_ns) for item in tmp_path.iterdir()} == before


@pytest.mark.parametrize("scope, annotated", [("abort:1", True), ("abort:0", False)])
def test_v1_scoped_finish_report_can_follow_the_aborted_terminal(tmp_path: Path, scope: str, annotated: bool) -> None:
    _write_archive(tmp_path, (
        ("run_started", {"run_uid": "original-run"}),
        ("run_abort", {"reason": "finalized"}),
        ("run_finished", {"reason": "aborted", "finalize_scope": "abort:1"}),
        ("finalize_step", {"scope": "abort:1", "step": "report_begun"}),
        ("report_generated", {"trigger": "finish", "content": "Scoped report", "finalize_scope": scope}),
    ))
    result = upcast_run(tmp_path)
    assert result.recorded_outcome == "aborted"
    assert result.study.state == d.StudyState.ABORTED
    assert bool(result.historical_annotation) == annotated
    if annotated:
        assert result.historical_annotation.evidence_sequences == (1, 2, 4)


def test_v1_ordinary_report_and_reopen_preserve_history(tmp_path: Path) -> None:
    _write_archive(tmp_path, (
        ("run_started", {"run_id": "archive"}),
        ("run_abort", {"reason": "operator"}),
        ("report_generated", {"trigger": "finish", "content": "Report"}),
        ("run_finished", {"outcome": "aborted"}),
        ("run_reopened", {}),
        ("run_finished", {"outcome": "completed", "after_seq": 0}),
    ))
    result = upcast_run(tmp_path)
    assert result.study.state == d.StudyState.OPEN
    assert [(outcome.recorded_outcome, outcome.historical_annotation) for outcome in result.outcomes] == [
        ("aborted", None),
    ]
    assert len(result.events) == 6


def test_v1_batch_import_and_corrupt_tail(tmp_path: Path) -> None:
    def event(sequence: int, kind: str | list[str], data: d.JSONMap) -> dict[str, object]:
        return {"v": 1, "seq": sequence, "ts": 1.0, "type": kind, "data": data,
                "trace_id": None, "span_id": None}

    members = [event(0, "run_started", {"run_uid": "batched"}),
               event(1, "run_loop_exited", {"reason": "aborted"})]
    batch = event(1, ["__looplab_event_batch_v1__"], {
        "schema": "looplab.event-batch/v1", "count": 2, "first_seq": 0, "last_seq": 1, "events": members,
    })
    log = tmp_path / "events.jsonl"
    log.write_text(json.dumps(batch) + "\n", encoding="utf-8")
    assert upcast_run(tmp_path).recorded_outcome == "aborted"
    with log.open("ab") as stream:
        stream.write(b'{"seq":')
    before = log.read_bytes()
    with pytest.raises(LegacyImportError, match="line 2"):
        upcast_run(tmp_path)
    assert log.read_bytes() == before
    log.write_text(json.dumps(batch), encoding="utf-8")
    with pytest.raises(LegacyImportError, match="line 1"):
        upcast_run(tmp_path)


def test_v1_sidecar_symlink_and_nested_names_are_refused(tmp_path: Path) -> None:
    _write_archive(tmp_path, (("run_started", {"run_uid": "archive"}),))
    with pytest.raises(LegacyImportError, match="direct"):
        upcast_run(tmp_path, sidecar_names=("../outside.json",))
    other = tmp_path / "outside.json"
    other.write_text('{"secret":"not part of the archive"}', encoding="utf-8")
    (tmp_path / "task.snapshot.json").symlink_to(other)
    with pytest.raises(LegacyImportError, match="symlink"):
        upcast_run(tmp_path)


def test_gate0_matched_pairs_measure_healthy_overhead_and_waste(tmp_path: Path) -> None:
    cases = sidecar_cases(frozenset({"verified"}), frozenset({"fit"}),
                          fault_schedule={"retry": "lost_reply_sequential_retry"})
    order = []

    def arm(name: str) -> Arm:
        def run(case: Gate0Case, root: Path) -> ArmObservation:
            assert not list(root.iterdir())
            (root / "trace").write_text(case.case_id, encoding="utf-8")
            order.append((case.case_id, name))
            first = ComputeRecord("fit", "first", 15)
            if name == "bash" and case.fault:
                return ArmObservation(1000, ("verified", "spurious"),
                                      (first, first, ComputeRecord("fit", "retry", 12)))
            return ArmObservation(100 if name == "bash" else 110, ("verified",), (first, first))

        return run

    result = run_gate0(cases, arm("bash"), arm("v2"), workspace=tmp_path)
    assert order == [("healthy", "bash"), ("healthy", "v2"), ("retry", "v2"), ("retry", "bash")]
    assert result.passed and result.healthy_overhead_ok
    assert result.healthy_overhead_pct == 10.0
    assert result.false_positives_prevented == 1
    assert result.duplicate_executions_prevented == 1
    assert result.duplicate_compute_seconds_saved == 12
    assert result.duplicate_compute_reduction_pct == 100
    assert not list(tmp_path.iterdir())


def test_gate0_rejects_excess_overhead_missing_evidence_and_no_improvement() -> None:
    case = Gate0Case("healthy", frozenset({"verified"}), required_work=frozenset({"fit"}))
    first = ComputeRecord("fit", "first", 4)
    raw = ArmObservation(100, ("verified", "spurious"), (first, ComputeRecord("fit", "retry", 4)))
    candidate = ArmObservation(111, (), ())
    result = compare_gate0((PairedObservation(case, raw, candidate),))
    assert not result.passed and result.healthy_overhead_pct == 11
    assert result.failures == ("Healthy overhead exceeds 10%", "healthy: required work was missing",
                               "healthy: LoopLab lost verified claims")
    same = compare_gate0((PairedObservation(case, raw, raw),))
    assert not same.passed and same.duplicate_compute_reduction_pct == 0
    fault = compare_gate0((PairedObservation(replace(case, fault="retry"), raw, raw),))
    assert not fault.passed and fault.healthy_overhead_pct is None
    with pytest.raises(ValueError, match="inconsistent evidence"):
        compare_gate0((PairedObservation(case, raw, replace(raw, compute=(first, replace(first, compute_seconds=5)))),))


def test_gate0_measures_command_arm_from_ledger(tmp_path: Path) -> None:
    script = (
        "import json, os; "
        "print(json.dumps({'claimed_improvements':[os.environ['LOOPLAB_GATE0_CASE']], "
        "'compute':[{'work_key':'fit','execution_id':os.environ['LOOPLAB_GATE0_FAULT'],'compute_seconds':3}]}))"
    )
    arm = CommandArm((sys.executable, "-c", script))
    result = arm(Gate0Case("paired", frozenset(), "restart"), tmp_path)
    assert result.wall_seconds > 0
    assert result.claimed_improvements == ("paired",)
    assert result.compute == (ComputeRecord("fit", "restart", 3),)
    with pytest.raises(ValueError, match="invalid command evidence ledger"):
        CommandArm((sys.executable, "-c", "print('{}')"))(Gate0Case("bad", frozenset()), tmp_path)
