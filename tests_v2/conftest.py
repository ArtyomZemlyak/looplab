"""In-memory implementations of the frozen port families."""

from collections.abc import Callable, Hashable, Iterable
from dataclasses import fields, replace
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from threading import RLock
from types import SimpleNamespace

import pytest

from looplab_v2 import create_kernel
from looplab_v2.core.ports import AuthorityView
from looplab_v2.protocol import dto as d


def _entity_key(row: d.FrozenDTO) -> Hashable:
    if isinstance(row, d.ProtocolRevision):
        return row.study_id, row.protocol_rev
    if isinstance(row, d.DriverLease):
        return row.study_id, row.driver_term
    if isinstance(row, d.StageRun):
        return row.attempt_id, row.stage_id, row.run_no
    return next(value for field in fields(row) if field.name.endswith("_id")
                and field.name != "namespace_id" and (value := getattr(row, field.name)) is not None)


class Authority:
    def __init__(self) -> None:
        self.lock = RLock()
        self.rows = {}
        self.receipts = {}
        self.journal = []
        self.outbox = {}
        self.now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        self.incarnation = "store-initial"
        self.reconciliation_required = False
        self.fail_commit = False
        self.applications = 0

    def capabilities(self) -> dict[str, bool]:
        return {"serializable": True}

    def health(self) -> d.StoreHealth:
        return d.StoreHealth(self.incarnation, reconciliation_required=self.reconciliation_required)

    def get_snapshot(self, query: d.AuthorityQuery) -> d.AuthoritySnapshot:
        cursor = d.Cursor(len(self.journal))
        snapshot = self.rows.get(query.namespace_id, d.AuthoritySnapshot(namespace_id=query.namespace_id))
        snapshot = replace(snapshot, cursor=cursor, store_incarnation_id=self.incarnation,
                           reconciliation_required=self.reconciliation_required)
        if query.study_id is None:
            return snapshot
        attempts = tuple(row for row in snapshot.attempts if row.study_id == query.study_id)
        return replace(
            snapshot, attempts=attempts, fact_refs=snapshot.study_fact_refs.get(query.study_id, ()),
            stages=tuple(row for row in snapshot.stages if any(a.attempt_id == row.attempt_id for a in attempts)),
            **{name: tuple(row for row in getattr(snapshot, name) if row.study_id == query.study_id)
               for name in ("studies", "revisions", "drivers", "cards", "experiments", "obligations", "occurrences")},
        )

    def get_receipt(self, key: d.CommandKey) -> d.CommandReceipt | None:
        return self.receipts.get(key)

    def transact(
        self, scopes: d.LockScope, apply: Callable[[AuthorityView, d.AuthorityTime], d.CommitPlan],
    ) -> d.CommitReceipt:
        with self.lock:
            plan = apply(self, d.AuthorityTime(self.now, self.incarnation))
            head = d.Cursor(len(self.journal))
            if plan.replayed:
                return d.CommitReceipt(plan.receipt, head, replayed=True)
            if self.fail_commit:
                raise RuntimeError("Injected authority commit failure")
            self.applications += 1
            if plan.events or plan.outbox:
                snapshot = self.get_snapshot(d.AuthorityQuery(scopes.namespace_id))
                updates = {}
                for field in fields(plan.changes):
                    merged = {_entity_key(row): row for row in getattr(snapshot, field.name)}
                    merged.update((_entity_key(row), row) for row in getattr(plan.changes, field.name))
                    updates[field.name] = tuple(merged.values())
                facts = set(snapshot.fact_refs)
                study_facts = {name: set(refs) for name, refs in snapshot.study_fact_refs.items()}
                for event in plan.events:
                    seq = len(self.journal) + 1
                    self.journal.append(replace(event, seq=seq))
                    if ref := event.payload.get("fact_ref"):
                        facts.add(ref)
                        if event.study_id:
                            study_facts.setdefault(event.study_id, set()).add(ref)
                self.rows[scopes.namespace_id] = replace(
                    snapshot, fact_refs=tuple(sorted(facts)),
                    study_fact_refs={name: tuple(sorted(refs)) for name, refs in study_facts.items()}, **updates,
                )
                self.outbox.update((row.key, row) for row in plan.outbox)
                head = d.Cursor(len(self.journal))
            receipt = replace(plan.receipt, committed_seq=head.seq) if plan.receipt else None
            if receipt:
                self.receipts[receipt.key] = receipt
            return d.CommitReceipt(receipt, head)

    def snapshot(self, query: d.AuthorityQuery, access: d.AccessContext) -> d.AuthoritySnapshot:
        assert query.namespace_id == access.namespace_id
        with self.lock:
            return self.get_snapshot(query)

    def events(self, cursor: d.Cursor | None, limit: int, access: d.AccessContext) -> d.EventPage:
        with self.lock:
            visible = [row for row in self.journal if row.seq > (cursor.seq if cursor else 0)
                       and row.namespace_id == access.namespace_id and row.visibility_class == "normal"]
            next_cursor = d.Cursor(visible[limit - 1].seq) if len(visible) > limit else None
            return d.EventPage(tuple(visible[:limit]), next_cursor)

    def add_obligation(self, obligation: d.Obligation) -> None:
        with self.lock:
            snapshot = self.rows[obligation.namespace_id]
            self.rows[obligation.namespace_id] = replace(snapshot, obligations=(*snapshot.obligations, obligation))


class Knowledge:
    def __init__(self) -> None:
        self.watermarks = {}

    def capabilities(self) -> dict[str, bool]:
        return {"projection": True}

    def apply(self, batch: d.ProjectionBatch, expected: d.ProjectionWatermark) -> d.ProjectionReceipt:
        assert self.watermark(batch.namespace_id) == expected
        assert batch.watermark.last_authority_seq >= expected.last_authority_seq
        self.watermarks[batch.namespace_id] = batch.watermark
        return d.ProjectionReceipt(batch.watermark, len(batch.events))

    def watermark(self, namespace_id: str) -> d.ProjectionWatermark:
        return self.watermarks.get(namespace_id, d.ProjectionWatermark(namespace_id))

    def query(self, query: d.GraphQuery, access: d.AccessContext) -> d.GraphPage:
        assert query.namespace_id == access.namespace_id
        return d.GraphPage()

    def search(self, query: d.RetrievalQuery, access: d.AccessContext) -> d.RetrievalPage:
        assert query.namespace_id == access.namespace_id
        return d.RetrievalPage()


class Sync:
    def __init__(self) -> None:
        self.targets = {}

    def capabilities(self) -> dict[str, bool]:
        return {"push": True}

    def pull(self, cursor: d.SyncCursor | None, limit: int, access: d.AccessContext) -> d.ChangePage:
        return d.ChangePage(tuple(row for row in self.targets.values()
                                  if row.target.namespace_id == access.namespace_id)[:limit])

    def push(self, batch: d.EditorialBatch, key: d.ActionKey) -> d.SyncReceipt:
        rows = []
        for i, intent in enumerate(batch.intents):
            row = d.RemoteRevision(
                intent.target, f"{key.action_id}:{i}", d.content_digest(intent.content), intent.content,
            )
            self.targets[row.target] = row
            rows.append(row)
        return d.SyncReceipt(tuple(rows))

    def readback(self, target: d.PublicationTarget) -> d.RemoteRevision:
        return self.targets[target]


class Artifacts:
    def __init__(self) -> None:
        self.blobs = {}

    def capabilities(self) -> dict[str, bool]:
        return {"full_byte_verify": True}

    def put(self, spec: d.BlobPut, chunks: Iterable[bytes], access: d.AccessContext) -> d.ArtifactReceipt:
        data = b"".join(chunks)
        ref = d.ArtifactRef(sha256(data).hexdigest())
        if spec.expected_sha256 is not None:
            assert ref.sha256 == spec.expected_sha256
        if spec.size_bytes is not None:
            assert spec.size_bytes == len(data)
        self.blobs[access.namespace_id, ref] = data
        return d.ArtifactReceipt(ref, len(data), True)

    def stat(self, ref: d.ArtifactRef, access: d.AccessContext) -> d.ArtifactMetadata | None:
        data = self.blobs.get((access.namespace_id, ref))
        return None if data is None else d.ArtifactMetadata(ref, len(data))

    def open(self, ref: d.ArtifactRef, span: d.ByteRange | None, access: d.AccessContext) -> BytesIO:
        data = self.blobs[access.namespace_id, ref]
        return BytesIO(data if span is None else data[span.start:span.end])

    def verify(self, ref: d.ArtifactRef, access: d.AccessContext) -> d.ArtifactReceipt:
        data = self.blobs.get((access.namespace_id, ref))
        return d.ArtifactReceipt(ref, len(data or b""), data is not None and sha256(data).hexdigest() == ref.sha256)

    def materialize(
        self, ref: d.ArtifactRef, target: d.MaterializationTarget, access: d.AccessContext,
    ) -> d.MaterializationReceipt:
        return d.MaterializationReceipt(ref, target, self.verify(ref, access).verified)


class Allocator:
    def __init__(self) -> None:
        self.reservations = {}
        self.released = set()

    def inventory(self, pool: d.PoolRef) -> d.InventorySnapshot:
        return d.InventorySnapshot(pool, "1", ({"id": "cpu:0"},))

    def plan(self, request: d.ResourceSpec, inventory: d.InventorySnapshot) -> d.AllocationPlan | d.NoPlacement:
        if request.accelerator_count:
            return d.NoPlacement("No accelerator in test pool")
        return d.AllocationPlan(inventory.pool, inventory.inventory_rev, ("cpu:0",), request)

    def reserve(self, plan: d.AllocationPlan, key: d.ActionKey) -> d.ReservationReceipt:
        if key not in self.reservations:
            self.reservations[key] = d.ReservationReceipt(d.ReservationRef(key.action_id), plan)
        return self.reservations[key]

    def reconcile(self, ref: d.ReservationRef) -> d.AllocationSnapshot:
        return d.AllocationSnapshot(ref, "RELEASED" if ref in self.released else "RESERVED", ("cpu:0",))

    def release(self, ref: d.ReservationRef, proof: d.ReleaseProof) -> d.ReleaseReceipt:
        assert proof.tree_terminated != proof.never_spawned
        self.released.add(ref)
        return d.ReleaseReceipt(ref, True)


class Compute:
    def __init__(self) -> None:
        self.launches = {}

    def capabilities(self) -> d.ComputeCapabilities:
        return d.ComputeCapabilities(("fake-cpu",))

    def launch(self, grant: d.ExecutionGrant) -> d.LaunchReceipt:
        if grant.invocation_key not in self.launches:
            ref = d.ExecutionRef(grant.invocation_key, f"pid:{len(self.launches)}", "test-boot")
            self.launches[grant.invocation_key] = d.LaunchReceipt(ref, grant.fence)
        return self.launches[grant.invocation_key]

    def reconcile(self, lookup: d.ExecutionLookup) -> d.ExecutionObservation:
        receipt = self.launches.get(lookup.invocation_key)
        return d.ExecutionObservation(lookup.invocation_key, lookup.fence,
                                      d.StageState.RUNNING if receipt else d.StageState.UNKNOWN,
                                      receipt.ref if receipt else None)

    def cancel(self, target: d.ExecutionRef, fence: d.ExecutionFence) -> d.CancelReceipt:
        return d.CancelReceipt(True, target.invocation_key in self.launches)


class Isolation:
    def __init__(self) -> None:
        self.boundaries = {}
        self.supported = d.IsolationCapabilities((d.IsolationContour.L0,), ())

    def probe(self, request: d.IsolationRequest) -> d.IsolationCapabilities:
        return self.supported

    def prepare(self, plan: d.BoundaryPlan, key: d.ActionKey) -> d.BoundaryReceipt:
        boundary = d.BoundaryReceipt(d.BoundaryRef(key.action_id), plan.invocation_key)
        self.boundaries[boundary.ref] = plan.request
        return boundary

    def attest(self, boundary: d.BoundaryRef, nonce: str) -> d.IsolationAttestation:
        request = self.boundaries[boundary]
        claims = {capability: True for capability in request.required_capabilities
                  if capability in self.supported.capabilities}
        return d.IsolationAttestation(request.contour, nonce=nonce, evidence_ref="fake-boundary", **claims)

    def destroy(self, boundary: d.BoundaryRef, fence: d.ExecutionFence) -> d.TeardownReceipt:
        return d.TeardownReceipt(boundary, self.boundaries.pop(boundary, None) is not None)


class Agent:
    def __init__(self) -> None:
        self.invocations = {}

    def capabilities(self) -> d.AgentCapabilities:
        return d.AgentCapabilities(("fake",))

    def invoke(self, request: d.AgentInvocation, key: d.ActionKey) -> d.AgentObservation:
        ref = d.AgentInvocationRef(key.action_id)
        return self.invocations.setdefault(ref, d.AgentObservation(ref, "SUCCEEDED", request.envelope.context))

    def observe(self, ref: d.AgentInvocationRef) -> d.AgentObservation:
        return self.invocations[ref]

    def cancel(self, ref: d.AgentInvocationRef, claim: d.ClaimToken) -> d.CancelReceipt:
        return d.CancelReceipt(True, ref in self.invocations)


class Waves:
    def __init__(self, agent: Agent) -> None:
        self.agent = agent
        self.receipts = {}

    def dispatch(self, order: d.WaveOrder, key: d.ActionKey) -> d.WaveRef:
        ref = d.WaveRef(order.wave_id)
        results = tuple(self.agent.invoke(request, d.ActionKey(f"{key.action_id}:{i}"))
                        for i, request in enumerate(order.invocations))
        self.receipts[ref] = d.WaveReceipt(ref, "SUCCEEDED", results, f"manifest:{order.wave_id}")
        return ref

    def observe(self, wave: d.WaveRef) -> d.WaveReceipt:
        return self.receipts[wave]

    def cancel(self, wave: d.WaveRef, claim: d.ClaimToken) -> d.CancelReceipt:
        return d.CancelReceipt(True, wave in self.receipts)


class EventDelivery:
    def __init__(self) -> None:
        self.deliveries = {}

    def deliver(self, batch: d.DeliveryBatch, key: d.ActionKey) -> d.DeliveryReceipt:
        return self.deliveries.setdefault(key, d.DeliveryReceipt(batch.cursor, len(batch.events)))


class Publications:
    def __init__(self) -> None:
        self.revisions = {}

    def publish(self, plan: d.ApprovedPublication, key: d.ActionKey) -> d.PublicationReceipt:
        assert plan.approval_ref
        row = d.PublicationReceipt(plan.target, key.action_id, plan.content_ref.sha256)
        self.revisions[plan.target] = row
        return row

    def readback(self, target: d.PublicationTarget) -> d.ReadbackReceipt:
        row = self.revisions[target]
        return d.ReadbackReceipt(target, row.version, row.digest, True)


class Blades:
    def __init__(self) -> None:
        self.manifests = {}

    def install(self, bundle: d.VerifiedBundle, actor: d.OwnerGrant) -> d.BladeRevision:
        assert actor.access.role == "owner"
        manifest = bundle.manifest
        selection = d.BladeSelection(manifest.blade_id, manifest.version)
        self.manifests[selection] = manifest
        return d.BladeRevision(selection, manifest.manifest_digest, manifest.code_digest)

    def resolve(self, selection: d.BladeSelection) -> d.FrozenManifest:
        return self.manifests[selection]

    def match(self, trigger: d.Trigger, policy: d.PolicySnapshot) -> tuple[d.FrozenManifest, ...]:
        return tuple(self.manifests.values())

    def selftest(self, revision: d.BladeRevision, corpus: d.FixtureRef) -> d.TestReport:
        return d.TestReport(revision.selection in self.manifests, 1, 1, corpus.artifact.sha256)


@pytest.fixture
def lab() -> SimpleNamespace:
    authority = Authority()
    agent = Agent()
    ports = {
        "knowledge": Knowledge(),
        "knowledge_sync": Sync(),
        "artifacts": Artifacts(),
        "compute": Compute(),
        "allocator": Allocator(),
        "isolation": Isolation(),
        "agent": agent,
        "waves": Waves(agent),
        "event_sink": EventDelivery(),
        "publisher": Publications(),
        "blades": Blades(),
    }

    def accept(obligation: d.Obligation, payload: d.JSONMap) -> d.AcceptanceReceipt:
        if obligation.kind == "paired_comparison":
            # The fake verifier authors its verdict independently of worker input.
            return d.AcceptanceReceipt(True, "paired:" + obligation.obligation_id, payload={
                "scientific_assessment": "KILL", "implementation_assessment": "CLEAN",
            })
        return d.AcceptanceReceipt(payload == {"verified": True}, "accepted:" + obligation.obligation_id)

    service = create_kernel(authority, **ports, accept=dict.fromkeys(d.AcceptanceMode, accept))
    return SimpleNamespace(
        service=service,
        authority=authority,
        **ports,
        owner=d.AccessContext("owner", "ns", "owner-session", "owner"),
        driver=d.AccessContext("driver", "ns", "driver-session", "driver", ("drive",)),
        worker=d.AccessContext("worker", "ns", "worker-session", capabilities=("read", "claim", "ack")),
        runner=d.AccessContext("runner", "ns", "runner-session",
                               capabilities=("compute:place", "compute:observe", "compute:score")),
    )
