"""Conformance cases driven through the frozen port interfaces.

Use disposable adapters. The cases create namespaced records, run a small stage,
and publish to the configured fixture target. Environment-specific prerequisites
such as fixture blobs, a remote connector, or a compute pool belong to the factory.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from typing import TypeVar, cast

from looplab_v2.core import ports
from looplab_v2.protocol import dto as d
from looplab_v2.protocol.errors import ErrorCode as E, ProtocolError

from .fault_drivers import (
    CrashBeforeAck, FaultAdapter, LostReply, RateLimited, SerializationConflict,
    crash_before_ack, lost_reply, rate_limit, serialization_conflict,
)


class ContractViolation(AssertionError):
    """The adapter responded, but its observable behavior violated the contract."""


@dataclass(frozen=True, slots=True)
class ContractFixtures:
    """Override the defaults when a fixture deployment requires provisioned inputs."""

    pool: d.PoolRef = d.PoolRef("port-test")
    resources: d.ResourceSpec = d.ResourceSpec()
    stage: d.StageSpec = d.StageSpec("test", "eval", ("python", "-c", "print('port-test')"))
    boundary: d.BoundaryRef | None = None
    reservation: d.ReservationRef | None = None
    store_incarnation_id: str | None = None
    bind_reservation: Callable[[d.ReservationRef, str, d.ExecutionFence], None] | None = None
    provider: str = "fake"
    model: str = "fixture"
    connector_id: str = "port-test"
    sync_remote_id: str | None = None
    sync_entity_id: str = "entity"
    sync_render: Callable[[str, str, str], str] | None = None
    approval_ref: str = "port-test-approval"
    publication_remote_id: str | None = None
    publication_content: bytes = b"port-test publication"
    drain_delivery: Callable[[], None] | None = None
    blade_bundle: d.VerifiedBundle | None = None
    blade_corpus: d.FixtureRef | None = None
    knowledge_events: Callable[[str], tuple[d.AuthorityEvent, ...]] | None = None
    corrupt_blob: Callable[[d.ArtifactRef, d.AccessContext], None] | None = None
    retry_serialization: bool = False
    await_wave: Callable[[d.WaveRef], d.WaveReceipt] | None = None


@dataclass(frozen=True, slots=True)
class CaseContext:
    namespace: str
    workspace: Path
    fixtures: ContractFixtures

    @property
    def owner(self) -> d.AccessContext:
        return d.AccessContext("port-test-owner", self.namespace, self.namespace, "owner")

    @property
    def outsider(self) -> d.AccessContext:
        return d.AccessContext("port-test-outsider", self.namespace + "-other", role="owner")

    def key(self, operation: str) -> d.ActionKey:
        return d.ActionKey(f"{self.namespace}:{operation}")


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ContractViolation(message)


def _refused(
    operation: Callable[[], object], errors: type[Exception] | tuple[type[Exception], ...],
    message: str, *, codes: tuple[E, ...] = (),
) -> None:
    try:
        operation()
    except errors as error:
        if codes:
            _require(isinstance(error, ProtocolError) and error.code in codes,
                     f"{message} (received {error})")
        return
    raise ContractViolation(message)


def _authority_transactions(store: ports.AuthorityStore, ctx: CaseContext) -> None:
    query = d.AuthorityQuery(ctx.namespace)
    scope = d.LockScope(ctx.namespace, ("port-test",))
    key = d.CommandKey(ctx.owner.principal_id, ctx.namespace, "create")
    study = d.Study(ctx.namespace, ctx.namespace, "port-test", "fixture")
    head = store.snapshot(query, ctx.owner).cursor

    def apply(view: ports.AuthorityView, clock: d.AuthorityTime, *, body: str = "first") -> d.CommitPlan:
        _require(clock.store_incarnation_id == store_incarnation,
                 "Transaction authority clock used a different store incarnation")
        digest = d.content_digest(body)
        existing = view.get_receipt(key)
        if existing is not None:
            if existing.request_digest != digest:
                raise ProtocolError(E.IDEMPOTENCY_PAYLOAD_MISMATCH, "Changed command body")
            return d.CommitPlan(existing, replayed=True)
        event = d.AuthorityEvent(ctx.namespace, ctx.namespace, "port-test.created",
                                 ctx.owner.principal_id, study_id=study.study_id)
        outbox = d.OutboxItem(ctx.key("outbox"), ctx.namespace, study.study_id, "fixture", study.study_id)
        return d.CommitPlan(d.CommandReceipt(key, digest, {"study": study.study_id}),
                            (event,), d.AuthorityChanges(studies=(study,)), (outbox,))

    health = store.health()
    store_incarnation = health.store_incarnation_id
    _require(health.healthy and store_incarnation, "Authority store is unavailable")
    proxy = FaultAdapter(store, serialization_conflict(), lost_reply())
    _refused(lambda: proxy.transact(scope, apply), SerializationConflict, "Expected SQLSTATE 40001")
    _require(store.snapshot(query, ctx.owner).cursor == head, "Conflict advanced the journal")
    _refused(lambda: proxy.transact(scope, apply), LostReply, "Expected a lost reply after commit")
    replay = store.transact(scope, apply)
    _require(replay.replayed and replay.receipt is not None, "A committed command was not replayed")
    _refused(lambda: store.transact(scope, lambda view, now: apply(view, now, body="different")),
             ProtocolError, "Changed arguments were accepted under a committed CommandKey",
             codes=(E.IDEMPOTENCY_PAYLOAD_MISMATCH,))
    page = store.events(head, 100, ctx.owner)
    matching = tuple(event for event in page.items if event.event_id == ctx.namespace)
    _require(len(matching) == 1 and matching[0].seq == replay.receipt.committed_seq,
             "Receipt and journal disagree after retry")
    snap = store.snapshot(query, ctx.owner)
    _require(snap.studies.count(study) == 1 and snap.store_incarnation_id == store_incarnation,
             "Receipt replay did not preserve the committed study and incarnation")
    outside = store.events(head, 100, ctx.outsider)
    _require(all(event.namespace_id == ctx.outsider.namespace_id for event in outside.items),
             "Authority journal crossed a namespace boundary")


def _authority_rollback(store: ports.AuthorityStore, ctx: CaseContext) -> None:
    scope = d.LockScope(ctx.namespace, ("port-test",))
    query = d.AuthorityQuery(ctx.namespace)
    before = store.snapshot(query, ctx.owner)
    attempts = 0

    def apply(view: ports.AuthorityView, _: d.AuthorityTime) -> d.CommitPlan:
        nonlocal attempts
        attempts += 1
        _require(view.get_snapshot(query).cursor == before.cursor, "Rollback changed the snapshot")
        if attempts == 1:
            raise SerializationConflict("Injected rollback inside the transaction")
        return d.CommitPlan()

    if ctx.fixtures.retry_serialization:
        store.transact(scope, apply)
        _require(attempts == 2, "Serialization retry did not rerun the transaction callback")
    else:
        _refused(lambda: store.transact(scope, apply), SerializationConflict,
                 "Transaction callback failure did not propagate")
        store.transact(scope, apply)
    _require(store.snapshot(query, ctx.owner) == before, "Failed transaction changed durable state")


def _knowledge_watermark(store: ports.KnowledgeStore, ctx: CaseContext) -> None:
    start = store.watermark(ctx.namespace)
    events = (d.AuthorityEvent(ctx.namespace, ctx.namespace, "port-test.projected",
                              ctx.owner.principal_id, seq=start.last_authority_seq + 1),)
    end = d.ProjectionWatermark(ctx.namespace, events[-1].seq)
    receipt = store.apply(d.ProjectionBatch(ctx.namespace, events, end), start)
    _require(receipt.watermark == store.watermark(ctx.namespace) == end,
             "Projection receipt does not match the durable watermark")
    _refused(lambda: store.apply(d.ProjectionBatch(ctx.namespace, (), start), end),
             (ProtocolError, ValueError), "A backwards projection watermark was accepted")
    _refused(lambda: store.apply(d.ProjectionBatch(ctx.namespace, events, end), start),
             (ProtocolError, ValueError), "A stale expected watermark was accepted")
    _require(store.watermark(ctx.namespace) == end, "A rejected projection changed its watermark")


def _knowledge_access(store: ports.KnowledgeStore, ctx: CaseContext) -> None:
    """Optional adapter-specific seeding for graph schemas the port does not define."""
    seed = ctx.fixtures.knowledge_events
    if seed is None:
        raise ContractViolation("Knowledge projection fixture was not supplied")
    events = seed(ctx.namespace)
    _require(bool(events), "Knowledge fixture must provide projection events")
    start = store.watermark(ctx.namespace)
    _require(all(event.namespace_id == ctx.namespace for event in events)
             and events[0].seq > start.last_authority_seq, "Knowledge fixture used invalid event scope")
    store.apply(d.ProjectionBatch(ctx.namespace, events, d.ProjectionWatermark(ctx.namespace, events[-1].seq)), start)
    query = d.GraphQuery(ctx.namespace, entity_id="port-test-concept")
    retrieval = d.RetrievalQuery(ctx.namespace, "port-test-private-alias", limit=1)
    for domains in (("search",), ("embeddings",), ("search", "embeddings")):
        page = store.query(replace(query, domain_ids=domains), ctx.owner)
        matches = [row for row in page.entities or page.items if row.get("entity_id") == query.entity_id]
        _require(len(matches) == 1, "Owner did not retrieve exactly one shared concept across domains")
    _require(bool(store.search(retrieval, ctx.owner).items), "The private alias fixture was not indexed")
    restricted = replace(ctx.owner, principal_id="port-test-reader", role="worker", capabilities=("read",))
    hidden = store.search(retrieval, restricted)
    _require(not hidden.items and hidden.next_cursor is None, "Private alias or hidden result count leaked")
    try:
        outside = store.query(query, ctx.outsider)
    except ProtocolError as error:
        _require(error.http_status in (403, 404), "Cross-namespace query had an unexpected refusal")
    else:
        _require(not (outside.items or outside.entities or outside.edges or outside.next_cursor),
                 "Graph query exposed another namespace")


def _sync_conflict(sync: ports.KnowledgeSync, ctx: CaseContext) -> None:
    target = d.PublicationTarget(ctx.fixtures.connector_id, ctx.fixtures.sync_remote_id or ctx.namespace, ctx.namespace)
    render = ctx.fixtures.sync_render or (lambda _ns, _eid, body: body)
    intent = d.SyncIntent(target, ctx.fixtures.sync_entity_id, None, None,
                          render(ctx.namespace, ctx.fixtures.sync_entity_id, "First revision"))
    batch = d.EditorialBatch((intent,))
    key = ctx.key("sync-first")
    proxy = FaultAdapter(sync, lost_reply("push"))
    _refused(lambda: proxy.push(batch, key), LostReply, "Expected sync reply loss after push")
    initial = sync.push(batch, key)
    _require(len(initial.revisions) == 1 and not initial.conflicts, "Initial sync push failed")
    first = initial.revisions[0]
    _require(first.target == target and first.version and first.digest, "Sync receipt lacks revision evidence")
    _require(_remote_identity(sync.readback(target)) == _remote_identity(first), "Pushed revision failed readback")
    updated_intent = replace(intent, base_version=first.version, base_digest=first.digest,
                             content=render(ctx.namespace, ctx.fixtures.sync_entity_id, "Second revision"))
    update = sync.push(d.EditorialBatch((updated_intent,)), ctx.key("sync-second"))
    _require(len(update.revisions) == 1 and not update.conflicts, "Matching optimistic update failed")
    second = update.revisions[0]
    _require(second.digest != first.digest and second.version != first.version, "Edit did not advance revision")
    stale = sync.push(d.EditorialBatch((replace(
        updated_intent, content=render(ctx.namespace, ctx.fixtures.sync_entity_id, "Stale write"),
    ),)), ctx.key("sync-stale"))
    _require(stale.conflicts == (target,) and not stale.revisions, "Optimistic sync overwrote a newer revision")
    _require(_remote_identity(sync.readback(target)) == _remote_identity(second),
             "Conflicting push changed the remote revision")
    pulled = sync.pull(None, 100, ctx.owner)
    _require(any(row.target == target and row.digest == second.digest for row in pulled.items),
             "Pull omitted the published revision")
    try:
        outside = sync.pull(None, 100, ctx.outsider)
    except ProtocolError as error:
        _require(error.http_status == 403, "Cross-namespace pull had an unexpected refusal")
    else:
        _require(all(row.target.namespace_id == ctx.outsider.namespace_id for row in outside.items),
                 "Pull exposed another namespace")


def _remote_identity(revision: d.RemoteRevision) -> tuple[d.PublicationTarget, str, str]:
    return revision.target, revision.version, revision.digest


def _artifact_roundtrip(store: ports.ArtifactStore, ctx: CaseContext) -> None:
    data = b"port-test\x00stream\xff" + ctx.namespace.encode()
    ref = d.ArtifactRef(sha256(data).hexdigest())
    blob = d.BlobPut(size_bytes=len(data), expected_sha256=ref.sha256)
    saved = store.put(blob, iter((data[:5], data[5:])), ctx.owner)
    _require(saved == d.ArtifactReceipt(ref, len(data), True), "Put did not verify the full-byte digest")
    meta = store.stat(ref, ctx.owner)
    _require(meta is not None and meta.ref == ref and meta.size_bytes == len(data), "Artifact metadata disagrees")
    with store.open(ref, None, ctx.owner) as stream:
        _require(sha256(stream.read()).hexdigest() == ref.sha256, "Readback digest differs from the CAS address")
    with store.open(ref, d.ByteRange(2, 7), ctx.owner) as stream:
        _require(stream.read() == data[2:7], "Byte range is not half-open")
    _require(store.verify(ref, ctx.owner) == saved, "Stored object failed full-byte verification")
    _refused(lambda: store.put(blob, (b"!" + data[1:],), ctx.owner),
             (ProtocolError, ValueError, OSError), "Put accepted bytes that disagreed with the declared hash")
    destination = ctx.workspace / "materialized"
    target = d.MaterializationTarget(str(destination))
    receipt = store.materialize(ref, target, ctx.owner)
    _require(receipt.verified and receipt.ref == ref and destination.read_bytes() == data,
             "Materialization differs from the verified object")
    _require(not destination.stat().st_mode & 0o222, "Read-only materialization has write bits set")
    # The test owns this destination. Making it writable must not expose the CAS inode.
    destination.chmod(0o600)
    destination.write_bytes(b"fixture overwrite")
    _require(store.verify(ref, ctx.owner) == saved, "Materialization could mutate CAS bytes")


def _artifact_corruption(store: ports.ArtifactStore, ctx: CaseContext) -> None:
    corrupt = ctx.fixtures.corrupt_blob
    if corrupt is None:
        raise ContractViolation("Backing blob tamper fixture was not supplied")
    saved = store.put(d.BlobPut(), (ctx.namespace.encode(),), ctx.owner)
    corrupt(saved.ref, ctx.owner)
    try:
        result = store.verify(saved.ref, ctx.owner)
    except (ProtocolError, ValueError, OSError):
        return
    _require(not result.verified, "Full-byte verification attested corrupted backing bytes")


def _compute_launch(compute: ports.ComputeBackend, ctx: CaseContext) -> None:
    _require(isinstance(compute.capabilities(), d.ComputeCapabilities), "Missing compute capabilities")
    fence = d.ExecutionFence(ctx.fixtures.store_incarnation_id or ctx.namespace, 1)
    key = ctx.namespace
    grant = d.ExecutionGrant(key, d.content_digest(ctx.fixtures.stage), fence,
                             ctx.fixtures.reservation or d.ReservationRef(key),
                             ctx.fixtures.boundary or d.BoundaryRef(key), ctx.fixtures.stage)
    missing = compute.reconcile(d.ExecutionLookup(key, fence))
    _require(missing.state == d.StageState.UNKNOWN and missing.release_proof is None,
             "A missing execution appeared settled or safely released")
    proxy = FaultAdapter(compute, lost_reply("launch"))
    _refused(lambda: proxy.launch(grant), LostReply, "Expected launch reply loss")
    receipt = compute.launch(grant)
    try:
        _require(receipt.ref.invocation_key == key and receipt.fence == fence,
                 "Launch receipt did not bind the invocation and execution fence")
        _require(compute.launch(grant).ref == receipt.ref, "Exact retry launched a second execution")
        observation = compute.reconcile(d.ExecutionLookup(key, fence, receipt.ref))
        _require(observation.ref == receipt.ref and observation.fence == fence,
                 "Reconciliation lost the exact execution identity")
    finally:
        if receipt.fence == fence and receipt.ref.invocation_key == key:
            cancelled = compute.cancel(receipt.ref, fence)
            _require(cancelled.checkpoint == "not_collected", "Cancellation invented checkpoint collection")


def _allocator_reservation(allocator: ports.ResourceAllocator, ctx: CaseContext) -> None:
    inventory = allocator.inventory(ctx.fixtures.pool)
    _require(inventory.pool == ctx.fixtures.pool and inventory.inventory_rev, "Inventory omitted pool identity")
    request = ctx.fixtures.resources
    plan = allocator.plan(request, inventory)
    _require(isinstance(plan, d.AllocationPlan) and plan.request == request and plan.resource_ids,
             "Fixture resources could not be planned")
    _require(
        len(set(plan.resource_ids)) == len(plan.resource_ids) >= request.accelerator_count,
        "Allocation plan is partial or duplicates devices",
    )
    key = ctx.key("reserve")
    # Exact concurrent retries must see the same reservation.
    rendezvous = Barrier(2, timeout=5)

    def reserve() -> d.ReservationReceipt:
        rendezvous.wait()
        return allocator.reserve(plan, key)

    with ThreadPoolExecutor(max_workers=2) as executor:
        calls = [executor.submit(reserve) for _ in range(2)]
        first, retry = (call.result() for call in calls)
    fence = d.ExecutionFence(ctx.fixtures.store_incarnation_id or ctx.namespace, 1)
    if ctx.fixtures.bind_reservation:
        ctx.fixtures.bind_reservation(first.ref, ctx.namespace, fence)
    try:
        _require(first == retry and first.plan == plan, "Reservation changed under exact concurrent retry")
        active = allocator.reconcile(first.ref)
        _require(active.ref == first.ref and set(active.resource_ids) == set(plan.resource_ids)
                 and active.state.upper() not in {"RELEASED", "UNKNOWN"}, "Reservation lost planned custody")
        if request.exclusive or request.accelerator_count:
            _refused(lambda: allocator.reserve(plan, ctx.key("competing-reserve")), ProtocolError,
                     "An occupied placement was reserved under another key",
                     codes=(E.RESOURCE_BUSY, E.PROTOCOL_REV_CONFLICT))
        no_proof = d.ReleaseProof(ctx.namespace, fence, "invalid")
        try:
            refused = allocator.release(first.ref, no_proof)
        except (ProtocolError, ValueError):
            refused = None
        _require(refused is None or not refused.released, "Resource released without termination proof")
        occupied = allocator.reconcile(first.ref)
        _require(occupied.state.upper() != "RELEASED", "Rejected release cleared occupied resources")
    finally:
        proof = d.ReleaseProof(ctx.namespace, fence, "port-test:never-spawned", never_spawned=True)
        _require(allocator.release(first.ref, proof).released, "Verified never-spawned release did not settle")


def _isolation_boundary(provider: ports.IsolationProvider, ctx: CaseContext) -> None:
    request = d.IsolationRequest()
    caps = provider.probe(request)
    _require(isinstance(caps, d.IsolationCapabilities) and d.IsolationContour.L0 in caps.contours,
             "Fixture provider must support L0")
    fence = d.ExecutionFence(ctx.namespace, 1)
    plan = d.BoundaryPlan(request, ctx.namespace, fence)
    key = ctx.key("boundary")
    receipt = provider.prepare(plan, key)
    try:
        _require(provider.prepare(plan, key) == receipt, "Boundary preparation duplicated an exact retry")
        attested = provider.attest(receipt.ref, receipt.nonce)
        _require(attested.contour == request.contour and attested.nonce == receipt.nonce and attested.evidence_ref,
                 "Boundary attestation was not bound to the prepared nonce and contour")
        _refused(lambda: provider.attest(receipt.ref, receipt.nonce + "-wrong"), ProtocolError,
                 "Provider attested an incorrect challenge", codes=(E.ISOLATION_UNENFORCEABLE,))
    finally:
        destroyed = provider.destroy(receipt.ref, fence)
        _require(destroyed.destroyed and destroyed.ref == receipt.ref, "Boundary teardown did not settle")
    # L0 boundaries cannot enforce these protected channels.
    required = ("label_confidentiality", "scorer_integrity", "device_exclusivity", "network_containment")
    unsupported = replace(plan, request=replace(request, required_capabilities=required))
    _require(not set(required).intersection(provider.probe(unsupported.request).capabilities),
             "Cooperative boundary advertised protected channels")
    _refused(lambda: provider.prepare(unsupported, ctx.key("unsupported")), ProtocolError,
             "Provider prepared a boundary for an unsupported capability",
             codes=(E.ISOLATION_UNENFORCEABLE,))


def _invocation(ctx: CaseContext) -> d.AgentInvocation:
    identifier = ctx.namespace
    payload = {"fixture": identifier}
    claim = d.ClaimToken(identifier, 1, ctx.owner.principal_id,
                         datetime.now(timezone.utc) + timedelta(minutes=5),
                         ctx.owner.session_id, ctx.namespace)
    envelope = d.TaskEnvelope(identifier, d.content_digest(payload), 1, "port-test/v1", payload)
    return d.AgentInvocation(envelope, ctx.fixtures.provider, ctx.fixtures.model, claim, 10.0)


def _agent_recovery(agent: ports.AgentBackend, ctx: CaseContext) -> None:
    request = _invocation(ctx)
    _require(request.provider in agent.capabilities().providers, "Fixture provider is not advertised")
    key = ctx.key("invoke")
    proxy = FaultAdapter(agent, rate_limit(), lost_reply("invoke"))
    _refused(lambda: proxy.invoke(request, key), RateLimited, "Expected transient 429")
    _refused(lambda: proxy.invoke(request, key), LostReply, "Expected lost invocation acknowledgement")
    result = agent.invoke(request, key)
    _require(result.ref.invocation_id and agent.observe(result.ref).ref == result.ref,
             "Observation lost the invocation identity")
    _require(agent.invoke(request, key).ref == result.ref, "Invocation was duplicated after retry")
    if result.state.upper() not in {"SUCCEEDED", "FAILED", "CANCELLED"}:
        _require(agent.cancel(result.ref, request.claim).requested, "Agent did not accept cancellation")


def _wave_recovery(waves: ports.WaveExecutor, ctx: CaseContext) -> None:
    invocation = _invocation(ctx)
    entries = (invocation, invocation)
    order = d.WaveOrder(ctx.namespace, entries, 2)
    key = ctx.key("wave")
    proxy = FaultAdapter(waves, crash_before_ack("dispatch"))
    _refused(lambda: proxy.dispatch(order, key), CrashBeforeAck, "Expected crash after wave dispatch")
    ref = waves.dispatch(order, key)
    receipt = ctx.fixtures.await_wave(ref) if ctx.fixtures.await_wave else waves.observe(ref)
    _require(ref.wave_id == order.wave_id and receipt.wave == ref, "Wave retry lost its identity")
    if receipt.state.upper() == "SUCCEEDED":
        successes = {row.ref.invocation_id for row in receipt.observations if row.state.upper() == "SUCCEEDED"}
        _require(len(successes) >= order.quorum and receipt.manifest_ref,
                 "Wave reported success without distinct quorum evidence")
    else:
        _require(waves.cancel(ref, entries[0].claim).requested, "Unsettled wave did not accept cancellation")
        if ctx.fixtures.await_wave:
            ctx.fixtures.await_wave(ref)
            raise ContractViolation("Fixture wave did not reach quorum")
    invalid = replace(order, wave_id=ctx.namespace + "-invalid", quorum=len(entries) + 1)
    _refused(lambda: waves.dispatch(invalid, ctx.key("bad-quorum")),
             (ProtocolError, ValueError), "Wave accepted a quorum greater than enrollment")


def _event_delivery(sink: ports.EventSink, ctx: CaseContext) -> None:
    event = d.AuthorityEvent(ctx.namespace, ctx.namespace, "port-test.delivered", ctx.owner.principal_id, seq=1)
    batch = d.DeliveryBatch((event,), d.Cursor(1))
    key = ctx.key("deliver")
    proxy = FaultAdapter(sink, crash_before_ack())
    _refused(lambda: proxy.deliver(batch, key), CrashBeforeAck, "Expected crash before delivery acknowledgement")
    if ctx.fixtures.drain_delivery:
        ctx.fixtures.drain_delivery()
    result = sink.deliver(batch, key)
    pending = result.cursor == d.Cursor() and result.delivered == 0 and not ctx.fixtures.drain_delivery
    _require(pending or (result.cursor == batch.cursor and 0 <= result.delivered <= len(batch.events)),
             "Redelivery advanced beyond its batch or produced an invalid count")
    _refused(lambda: sink.deliver(replace(batch, cursor=d.Cursor(2)), key),
             (ProtocolError, ValueError), "Event delivery accepted new input under an existing action key")


def _publisher_readback(publisher: ports.Publisher, ctx: CaseContext) -> None:
    target = d.PublicationTarget(ctx.fixtures.connector_id, ctx.fixtures.publication_remote_id or ctx.namespace,
                                 ctx.namespace)
    ref = d.ArtifactRef(sha256(ctx.fixtures.publication_content).hexdigest())
    plan = d.ApprovedPublication(target, ref, ctx.fixtures.approval_ref)
    _refused(lambda: publisher.publish(replace(plan, approval_ref=""), ctx.key("unapproved")),
             (ProtocolError, ValueError), "Publisher accepted a plan without approval")
    key = ctx.key("publish")
    proxy = FaultAdapter(publisher, lost_reply("publish"))
    _refused(lambda: proxy.publish(plan, key), LostReply, "Expected publication reply loss")
    confirmed = publisher.publish(plan, key)
    _require(confirmed.target == target and confirmed.version and confirmed.digest == ref.sha256,
             "Publication receipt lacks the intended content and target")
    _require(publisher.publish(plan, key) == confirmed, "Publication retry changed the revision")
    readback = publisher.readback(target)
    _require(readback.verified and (readback.target, readback.version, readback.digest)
             == (target, confirmed.version, confirmed.digest), "Readback failed to confirm published bytes")
    stale = replace(plan, base_version="port-test-stale")
    _refused(lambda: publisher.publish(stale, ctx.key("publish-stale")),
             (ProtocolError, ValueError), "Publisher allowed an optimistic overwrite")
    _require(publisher.readback(target) == readback, "A refused overwrite changed the published revision")


def _blade_pin(registry: ports.BladeRegistry, ctx: CaseContext) -> None:
    manifest_data = {"fixture": ctx.namespace, "triggers": ("port-test.started",)}
    code_digest = sha256(b"port-test blade").hexdigest()
    manifest = d.FrozenManifest(ctx.namespace, "1.0.0", "port-test-kind", d.content_digest(manifest_data),
                                code_digest, manifest=manifest_data)
    bundle = ctx.fixtures.blade_bundle or d.VerifiedBundle(manifest, d.ArtifactRef(code_digest))
    manifest = bundle.manifest
    corpus = ctx.fixtures.blade_corpus or d.FixtureRef(d.ArtifactRef(sha256(b"port-test corpus").hexdigest()))
    selection = d.BladeSelection(manifest.blade_id, manifest.version)
    unauthorized = d.OwnerGrant(replace(ctx.owner, role="worker"))
    _refused(lambda: registry.install(bundle, unauthorized), (ProtocolError, ValueError),
             "A worker installed an authority blade")
    installed = registry.install(bundle, d.OwnerGrant(ctx.owner))
    _require(installed.selection == selection and registry.resolve(selection) == manifest,
             "Installed blade did not resolve to the pinned manifest")
    changed = replace(manifest, code_digest=sha256(b"changed blade").hexdigest())
    _refused(lambda: registry.install(replace(bundle, manifest=changed), d.OwnerGrant(ctx.owner)),
             (ProtocolError, ValueError), "A pinned blade version was overwritten")
    _require(registry.resolve(selection) == manifest, "Refused install changed an existing pin")
    report = registry.selftest(installed, corpus)
    _require(report.passed and report.positive_count > 0 and report.negative_count > 0 and report.evidence_ref,
             "Selftest omitted positive or negative evidence")
    revision = d.ProtocolRevision(ctx.namespace, 1, "measurement", "admission")
    matched = registry.match(d.Trigger("port-test.started", ctx.namespace, ctx.namespace),
                             d.PolicySnapshot(revision, (selection,)))
    _require(matched == (manifest,), "Trigger matching omitted or changed the selected blade")


P = TypeVar("P")


@dataclass(frozen=True, slots=True)
class ContractCase:
    name: str
    check: Callable[[object, CaseContext], None]
    fixture: str | None = None


@dataclass(frozen=True, slots=True)
class Component:
    protocol: type
    cases: tuple[ContractCase, ...]


def _case(
    check: Callable[[P, CaseContext], None], name: str, fixture: str | None = None,
) -> ContractCase:
    return ContractCase(name, cast(Callable[[object, CaseContext], None], check), fixture)


CONTRACTS = {
    "authority": (Component(ports.AuthorityStore, (
        _case(_authority_transactions, "atomic command and lost reply"),
        _case(_authority_rollback, "serialization rollback"),
    )),),
    "knowledge": (
        Component(ports.KnowledgeStore, (
            _case(_knowledge_watermark, "monotonic projection watermark"),
            _case(_knowledge_access, "cross-domain graph and pre-retrieval ACL", "knowledge_events"),
        )),
        Component(ports.KnowledgeSync, (_case(_sync_conflict, "optimistic push, pull and readback"),)),
    ),
    "artifact": (Component(ports.ArtifactStore, (
        _case(_artifact_roundtrip, "full-byte verification and private materialization"),
        _case(_artifact_corruption, "backing blob tamper refusal", "corrupt_blob"),
    )),),
    "compute": (
        Component(ports.ComputeBackend, (_case(_compute_launch, "fenced launch recovery"),)),
        Component(ports.ResourceAllocator, (
            _case(_allocator_reservation, "atomic reservation and proof-based release"),
        )),
    ),
    "isolation": (Component(ports.IsolationProvider, (_case(_isolation_boundary, "fail-closed boundary"),)),),
    "agent": (
        Component(ports.AgentBackend, (_case(_agent_recovery, "rate-limited invocation recovery"),)),
        Component(ports.WaveExecutor, (_case(_wave_recovery, "wave retry and quorum"),)),
    ),
    "delivery": (
        Component(ports.EventSink, (_case(_event_delivery, "redelivery after crash"),)),
        Component(ports.Publisher, (_case(_publisher_readback, "approval, optimistic publish and readback"),)),
    ),
    "blades": (Component(ports.BladeRegistry, (_case(_blade_pin, "owner install, pin and selftest"),)),),
}
