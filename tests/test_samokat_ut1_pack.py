from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import distribution, entry_points
from importlib.resources import files
from io import StringIO
import json
from pathlib import Path
import sqlite3
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import numpy as np
import pytest

from looplab.adapters.compute import GangResourceAllocator, LocalInventoryProvider, NvidiaGPUProvider, accelerators
from looplab.adapters.delivery.confluence_plugin import ConfluencePublisher, Page
from looplab.adapters.delivery.outbox_publisher import (
    ApprovalSelection, FencedPublisher, PublicationOutbox, PublicationStatus,
)
from looplab.adapters.isolation.protected_vault import ProtectedSigner, ProtectedVault
from looplab.clients import cli, http_server
from looplab.clients.sdk import OWNER_HEADER, WORKER_HEADER, LoopLabClient, Reply
from looplab.packs import samokat_ut1 as pack
from looplab.packs.samokat_ut1 import ml_pipeline as ml, reporting_governance as reporting, research_redteam as research
from looplab.packs.samokat_ut1.composition import build_runtime
from looplab.packs.samokat_ut1.open8 import cart_bootstrap, manifest
from looplab.packs.samokat_ut1.pilot_worker import mirror as mirror_pilot
from looplab.packs.samokat_ut1.pilots import pair_status, plan_pair, submit_pair
from looplab.protocol import commands as c, dto as d
from looplab.runtime.managed_stage import capture_source_with_git

from .test_flex_plan import amend, snapshot, submit
from .ut1_fixtures import recipe
from looplab.protocol.errors import ErrorCode, ProtocolError

from .test_clients_and_delivery import TestClient, _Confluence


@pytest.mark.parametrize(("reported_name", "requested_name"), [
    ("NVIDIA H200", "H200"),
    ("nViDiA H200 141GB HBM3e", "H200"),
    ("NVIDIA Tesla  h200", "H200"),
    ("H200", "NVIDIA Tesla H200 141GB HBM3e"),
])
def test_native_h200_pair_placement(monkeypatch, tmp_path, reported_name, requested_name):
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.delenv("NVIDIA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(accelerators, "_query", lambda argv, **_: (
        f"0,GPU-a,{reported_name},143360\n1,GPU-b,{reported_name},143360\n"
        if argv[1].startswith("--query-gpu") else ""
    ))
    provider = LocalInventoryProvider(accelerators.CPUProvider(8, 65536), (NvidiaGPUProvider(),))
    allocator = GangResourceAllocator(provider, database=tmp_path / "leases.sqlite")
    try:
        request = replace(ml.h200(2), accelerator_model=requested_name)
        inventory = allocator.inventory(d.PoolRef("test-pool"))
        plan = allocator.plan(request, inventory)
        assert isinstance(plan, d.AllocationPlan)
        assert {item for item in plan.resource_ids if item.startswith("nvidia:")} == {"nvidia:GPU-a", "nvidia:GPU-b"}
        assert isinstance(allocator.plan(replace(request, accelerator_model="H200X"), inventory), d.NoPlacement)
    finally:
        allocator.close()


def test_cpu_guards_and_wave_policies():
    evidence = pack._selftest_context()
    assert ml.cpu_guards(evidence).accepted
    evidence["causal_cases"][0]["features"][0]["available_time"] = 2
    assert not ml.cpu_guards(evidence).accepted
    evidence = pack._selftest_context()
    evidence["frozen_steps"][-1] = {**evidence["frozen_steps"][-1], "tensor-3": "changed"}
    assert not ml.cpu_guards(evidence).accepted
    evidence = pack._selftest_context()
    evidence["banned_cases"][0] = {"eligible": 2, "banned": ["x"], "top5": ["y", "y"]}
    assert not ml.cpu_guards(evidence).accepted
    assert ml.h200(4, paired=True).topology == "2+2"
    assert ml.h200(4).gang == 4
    a, b = [ml.ReadyJob(name, ml.h200(2), True) for name in ("left", "right")]
    full = ml.ReadyJob("full", ml.h200(4), True)
    assert ml.ready_jobs((a, b), free_devices=4) == (a, b)
    assert ml.ready_jobs((a, full), free_devices=2) == ()
    assert ml.ready_jobs((a, full), free_devices=4) == (full,)
    assert ml.stage_plan({"fit": ["fit"], "predict": ["predict"]}, count=2, timeout_s=10)[1].needs == ("fit",)
    assert ml.score_only("parent", "eval", "other", "open", "a" * 64).stages[0].role == "score"


@pytest.mark.parametrize("tier", (d.InferentialTier.CONFIRMATORY_WAVE, d.InferentialTier.FINAL_LOCKBOX))
def test_protected_authority_one_shot_and_embargo(tmp_path, tier):
    from looplab import build_local_runtime

    signer = ProtectedSigner(b"test-key" * 4)
    release = "f" * 64
    with build_local_runtime(tmp_path / "authority", volatile_demo=True, verify_protected=signer.verify) as runtime:
        actor = runtime.owner
        contract = d.EvalContract("closed", "contract-digest", "physical-release", "rec",
                                  inferential_tier=tier, protected_release_digest=release)
        opened = runtime.service.start(
            c.StartCommand(create_spec=c.CreateStudySpec("locked", "recsys"), domain="lab",
                           protocol=c.ProtocolSpec(eval_contracts=(contract,))),
            actor,
        )
        assert opened.error is None, opened.error
        raw = b"frozen predictions"
        predictions_digest = sha256(raw).hexdigest()
        payload = c.ExperimentPayload("experiment", "hidden", "arm", "closed", "source", "cfg", (
            d.StageSpec("score", "score", evaluator_ref="contract:closed",
                        inputs={"predictions": f"artifact:{predictions_digest}"}),
        ), inferential_tier=tier)
        health = runtime.authority.health()
        binding = d.ProtectedBinding(actor.namespace_id, "locked", 1, health.store_incarnation_id, "hidden",
                                     d.content_digest(contract), release, d.content_digest(payload), "slot", "t1", tier,
                                     predictions_digest)
        vault = ProtectedVault(
            tmp_path / "private.sqlite", signer, authorize=lambda *_: True, create=True,
            registered=lambda bound: runtime.service.protected_registered(bound, actor),
        )
        admission = vault.admit(actor, binding, prediction_digest=sha256(raw).hexdigest(), allowed_slots=("slot",))
        submit = c.SubmitExperiment("locked", replace(payload, protected_admission=admission))
        assert runtime.service.submit(replace(submit, payload=payload), actor).error is not None
        registered = runtime.service.submit(submit, actor)
        assert registered.error is None, registered.error
        before = runtime.service.status(c.StatusCommand("locked", "full"), actor)
        assert not before.attempts and not before.stages and not before.obligations
        seen = []

        def score(bound, predictions):
            seen.append((bound, predictions))
            return b'{"value":7}'

        vault.score(actor, admission, raw, score)
        with pytest.raises(ProtocolError) as error:
            vault.score(actor, admission, raw, score)
        assert error.value.code == ErrorCode.LOCKBOX_EXHAUSTED
        assert seen == [(binding, raw)]
        assert runtime.service.status(c.StatusCommand("locked", "full"), actor) == before
        assert runtime.service.wait(c.WaitCommand(("hidden",), timeout_s=0), actor)["pending"] == ["hidden"]
        response = runtime.service.finish(c.FinishCommand("locked", "complete", "", ()), actor)
        assert response.response["study"].state == d.StudyState.DRAINING
        assert response.response["blockers"] == ("hidden",)

        def write(body):
            return runtime.artifacts.put(d.BlobPut(), (body,), actor).ref

        receipt = vault.disclose(actor, binding, write)
        assert runtime.service.submit(c.SubmitDisclosure("locked", replace(receipt, signature="fake")), actor).error
        assert runtime.service.submit(c.SubmitDisclosure("locked", receipt), actor).error is None
        assert runtime.service.wait(c.WaitCommand(("hidden",), timeout_s=0), actor)["settled"] == ["hidden"]
        after = runtime.service.status(c.StatusCommand("locked", "full"), actor)
        assert after.studies[0].state == d.StudyState.COMPLETED
        reopened = runtime.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("wrong", "recsys"), domain="lab",
            protocol=c.ProtocolSpec(eval_contracts=(replace(
                contract, inferential_tier=d.InferentialTier.EXPLORATORY, protected_release_digest=None,
            ),)),
        ), actor)
        assert reopened.error and reopened.error.code == ErrorCode.INVALID_REQUEST


def test_failed_score_is_permanently_burned(tmp_path):
    actor = d.AccessContext("owner", "ns", "session", "owner")
    signer = ProtectedSigner(b"a" * 32)
    digest = "f" * 64
    raw = b"predictions"
    binding = d.ProtectedBinding("ns", "study", 1, "inc", "attempt", digest, digest, digest, "first", "ticket",
                                 d.InferentialTier.FINAL_LOCKBOX, sha256(raw).hexdigest())
    path = tmp_path / "vault"
    with pytest.raises(sqlite3.OperationalError):
        ProtectedVault(path, signer, registered=lambda _: True, authorize=lambda *_: True)
    vault = ProtectedVault(path, signer, registered=lambda _: True, authorize=lambda *_: True, create=True)
    receipt = vault.admit(actor, binding, prediction_digest=sha256(raw).hexdigest(), allowed_slots=("first",))

    def fail(*_):
        raise OSError("scorer interrupted after first label read")

    with pytest.raises(OSError):
        vault.score(actor, receipt, raw, fail)
    with pytest.raises(ProtocolError) as error:
        vault.score(actor, receipt, raw, fail)
    assert error.value.code == ErrorCode.LOCKBOX_EXHAUSTED
    with pytest.raises(ProtocolError):
        vault.admit(actor, replace(binding, lockbox_ticket="new"), prediction_digest=sha256(raw).hexdigest(),
                    allowed_slots=("first",))


def test_vault_wave_freezes_every_slot_and_releases_after_explicit_invalidation(tmp_path):
    actor = d.AccessContext("owner", "ns", "session", "owner")
    raw = b"frozen"
    digest, predictions = "a" * 64, sha256(raw).hexdigest()
    left = d.ProtectedBinding("ns", "study", 1, "inc", "a", digest, digest, digest, "first", "t1",
                              d.InferentialTier.CONFIRMATORY_WAVE, predictions)
    right = replace(left, attempt_id="b", slot_id="second", lockbox_ticket="t2")
    registered, read = {left}, []
    path = tmp_path / "vault"
    signer = ProtectedSigner(b"a" * 32)
    hooks = {"registered": registered.__contains__, "authorize": lambda *_: True}
    vault = ProtectedVault(path, signer, create=True, **hooks)
    slots = ("first", "second")
    first = vault.admit(actor, left, prediction_digest=predictions, allowed_slots=slots)
    second = vault.admit(actor, right, prediction_digest=predictions, allowed_slots=slots)

    def score(binding, _raw):
        read.append(binding)
        return b"score"

    with pytest.raises(ProtocolError) as missing:
        vault.score(actor, first, raw, score)
    assert missing.value.code == ErrorCode.EMBARGO_ACTIVE and not read
    registered.add(right)
    vault.score(actor, first, raw, score)
    with pytest.raises(ProtocolError):
        vault.disclose(actor, left, lambda _: pytest.fail("the wave is still sealed"))
    with pytest.raises(FileExistsError):
        ProtectedVault(path, signer, create=True, **hooks)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT state FROM protected_tickets WHERE ticket = 't1'").fetchone() == ("SCORED",)
    vault = ProtectedVault(path, signer, **hooks)
    vault.invalidate(actor, right)
    vault.invalidate(actor, right)
    def write(body):
        return d.ArtifactRef(sha256(body).hexdigest())

    assert signer.verify(vault.disclose(actor, left, write))
    assert vault.disclose(actor, right, write).artifact == write(b'{"outcome":"INVALIDATED"}')
    with pytest.raises(ProtocolError) as spent:
        vault.score(actor, second, raw, score)
    assert spent.value.code == ErrorCode.LOCKBOX_EXHAUSTED and read == [left]


def test_vault_burn_commits_before_the_only_concurrent_reader(tmp_path):
    actor = d.AccessContext("owner", "ns", "session", "owner")
    raw = b"frozen"
    digest, predictions = "a" * 64, sha256(raw).hexdigest()
    binding = d.ProtectedBinding("ns", "study", 1, "inc", "a", digest, digest, digest, "first", "t1",
                                 d.InferentialTier.FINAL_LOCKBOX, predictions)
    inherited = {"registered": lambda _: True, "authorize": lambda *_: True}
    path = tmp_path / "vault"
    signer = ProtectedSigner(b"a" * 32)
    vault = ProtectedVault(path, signer, create=True, **inherited)
    second = ProtectedVault(path, signer, **inherited)
    admission = vault.admit(actor, binding, prediction_digest=predictions, allowed_slots=("first",))
    contacted, finish = Event(), Event()

    def scorer(*_):
        contacted.set()
        assert finish.wait(5)
        return b"score bytes"

    with ThreadPoolExecutor(max_workers=1) as pool:
        inflight = pool.submit(vault.score, actor, admission, raw, scorer)
        try:
            assert contacted.wait(5)
            with pytest.raises(ProtocolError) as error:
                second.score(actor, admission, raw, lambda *_: pytest.fail("another reader reached the scorer"))
            assert error.value.code == ErrorCode.LOCKBOX_EXHAUSTED
        finally:
            finish.set()
        inflight.result(timeout=5)


class _Waves:
    incomplete = False

    def __init__(self):
        self.orders = []

    def dispatch(self, order, key):
        assert key.action_id == order.wave_id
        self.orders.append(order)
        return d.WaveRef(order.wave_id)

    def wait(self, ref, _timeout):
        order = self.orders[-1]
        members = []
        for invoke in order.invocations:
            role = invoke.envelope.context["role"]
            session = d.content_digest((order.wave_id, role))
            members.append(d.AgentObservation(d.AgentInvocationRef(session), "SUCCEEDED", {
                "role": role, "input_digest": invoke.envelope.input_digest, "session": session,
            }, "readback"))
        return d.WaveReceipt(ref, "FAILED" if self.incomplete else "SUCCEEDED",
                             tuple(members[:3] if self.incomplete else members), "manifest")


def test_redteam_requires_five_reviews_before_carbon():
    roles = {name: research.Role(*value, "verified") for name, value in research.DEFAULT_MODELS.items()}
    roles[research.ARBITER] = research.Role("carbon", "carbon-4-high", "high", "verified")
    waves = _Waves()
    members = []

    def verify(obs, role):
        return {**obs.output, "provider": role.provider, "model": role.model, "reasoning": role.reasoning,
                "launcher_digest": role.launcher_digest, "accelerator_count": 0, "devices_isolated": True,
                "ref": d.ArtifactRef(obs.ref.invocation_id), "size_bytes": 1}

    def archive(rows):
        members.extend(rows)
        return d.ArtifactRef(d.content_digest(rows))

    custom = dict(research.DEFAULT_MODELS)
    member = next(iter(custom))
    provider, _, reasoning = custom[member]
    custom[member] = provider, "updated-model", reasoning
    profiles = {**roles, member: research.Role(*custom[member], "verified")}
    with pytest.raises(ValueError, match="Unexpected launcher"):
        research.RedTeam(waves, profiles, wait=waves.wait, verify=verify, archive=archive)
    research.RedTeam(waves, profiles, wait=waves.wait, verify=verify, archive=archive, expected_models=custom)
    panel = research.RedTeam(waves, roles, wait=waves.wait, verify=verify, archive=archive)
    when = datetime(2026, 12, 8, 8, tzinfo=timezone.utc)
    claim = d.ClaimToken("review", 1, "worker", when)
    slot = research.cycle_id("ns", "study", when)
    inputs = {"protocol_rev": 1, "input_hashes": ["source"], "registry_heads": ["head"], "evidence_refs": ["evidence"]}
    waves.incomplete = True
    with pytest.raises(ProtocolError):
        panel.run(slot, inputs, claim, timeout_s=5, budget_usd=1)
    assert [len(row.invocations) for row in waves.orders] == [5]
    waves.orders.clear()
    waves.incomplete = False
    panel.run(slot, inputs, claim, timeout_s=5, budget_usd=1)
    assert [len(row.invocations) for row in waves.orders] == [5, 1, 5, 1]
    assert len(members) == 12 and len({row.session for row in members}) == 12


def test_parent_guard_and_lost_write_reconciliation(tmp_path):
    content = b"<p>report</p>"
    actor = d.AccessContext("owner", "ns", "session", "owner")
    draft = reporting.publication_draft(
        namespace="ns", space="space", title="Cycle report", kind="redteam", page_id="child",
        expected_parent_id=reporting.REDTEAM_PARENT, base_version="1",
        content=content, artifact=d.ArtifactRef(sha256(content).hexdigest()),
        parent_anchor="comparison", approved_anchor="comparison", validate=lambda _: {"errors": 0},
    )
    outbox = PublicationOutbox(tmp_path / "outbox")
    key = reporting.enqueue_report(outbox, draft)
    job = outbox.get("ns", key)
    outbox.approve(ApprovalSelection(key, job.revision, draft.digest), actor)
    remote = _Confluence()
    remote.pages[reporting.REDTEAM_PARENT] = Page(reporting.REDTEAM_PARENT, "space", "Red-Team", "1")
    remote.pages["child"] = Page("child", "space", "Cycle report", "1", "<p>before</p>", "hub")
    publisher = ConfluencePublisher(outbox, remote, lambda *_: content, namespace_id="ns")
    assert outbox.deliver("ns", key, publisher).status == PublicationStatus.CONFLICT
    assert not remote.writes

    class LostReply(_Confluence):
        def write(self, preview, storage, base_version, key):
            page = super().write(preview, storage, base_version, key)
            self.pages[page.page_id] = replace(page, parent_id=preview.expected_parent_id)
            raise OSError("response lost")

    remote2 = LostReply()
    remote2.pages = {**remote.pages, "child": replace(remote.pages["child"], parent_id=reporting.REDTEAM_PARENT)}
    outbox2 = PublicationOutbox(tmp_path / "other-outbox")
    key = reporting.enqueue_report(outbox2, draft)
    job = outbox2.get("ns", key)
    outbox2.approve(ApprovalSelection(key, job.revision, draft.digest), actor)
    publisher2 = ConfluencePublisher(outbox2, remote2, lambda *_: content, namespace_id="ns")
    assert outbox2.deliver("ns", key, publisher2).status == PublicationStatus.UNKNOWN
    for _ in range(2):
        assert outbox2.deliver("ns", key, publisher2).status == PublicationStatus.PUBLISHED
    assert len(remote2.writes) == 1


def test_registry_reopen_and_memory_cas(tmp_path):
    journal = reporting.RegistryJournal(tmp_path / "journal.sqlite")
    head = ""
    for registry, states in {
        "bugs": ("DETECTED", "IMPACT_SCOPED", "FIX_TESTED", "VERIFIED", "PROPAGATING", "CLOSED", "REOPENED"),
        "problems": ("OPEN", "MITIGATED", "RESOLVED", "REOPENED"),
    }.items():
        for revision, state in enumerate(states, 1):
            event = {"registry": registry, "id": "item", "state": state, "revision": revision, "scope": "scope",
                     "reason": "observed", "evidence": ["valid"], "regression_ref": "valid",
                     "proofs": dict.fromkeys(reporting.BUG_PROOFS, "valid"),
                     "criteria": [{"passed": True, "evidence_ref": "valid"}]}
            bundle = {"parent": head, "cycle_id": f"{registry}-{revision}", "archive_ref": "valid",
                      "source_manifest_ref": "valid", "publication_ref": "valid", "events": [event]}
            head = journal.append(bundle, verify=lambda obj: obj == "valid")
            assert journal.append(bundle, verify=lambda _: False) == head
    assert journal.snapshot()[1]["bugs"]["item"]["state"] == "REOPENED"
    assert journal.snapshot()[1]["problems"]["item"]["state"] == "REOPENED"
    current = tmp_path / "current.md"
    current.write_bytes(b"Unmanaged\n")
    expected = sha256(current.read_bytes()).hexdigest()
    updated = reporting.update_memory(current, "Активная задача", expected_digest=expected)
    assert current.stat().st_size <= 12_000 and current.read_bytes().startswith(b"Unmanaged")
    assert next((tmp_path / "journal").glob("*.md")).read_bytes() == b"Unmanaged\n"
    with pytest.raises(reporting.RegistryConflict):
        reporting.update_memory(current, "obsolete", expected_digest=expected)
    with pytest.raises(ValueError):
        reporting.update_memory(current, "я" * 6000, expected_digest=updated)
    assert sha256(current.read_bytes()).hexdigest() == updated


def test_discovery_and_core_has_no_domain_dependency():
    assert next(iter(entry_points(group="looplab.packs", name="samokat-ut1"))).load() is pack.install
    root = Path(__file__).resolve().parents[1] / "looplab"
    assert all("samokat_ut1" not in path.read_text() for domain in ("core", "protocol")
               for path in (root / domain).rglob("*.py"))


def test_installed_ports_and_agent_manifest_discovery_agree():
    from looplab.adapters.agents.exec_backend import BackendRegistry

    entries = distribution("looplab").entry_points
    assert {row.name for row in entries if row.group == "console_scripts"} == {"ll", "looplab"}
    assert all(callable(row.load()) for row in entries)
    assert "codex" in BackendRegistry.from_yaml((), discover_plugins=True).backends
    root = files(pack)
    for folder in ("prompts", "skills"):
        assert len(tuple(path for path in root.joinpath(folder).iterdir() if path.name.endswith(".md"))) == 9


def test_pack_install_activate_and_issue_native_guard(tmp_path):
    from looplab.packs.samokat_ut1.composition import build_runtime

    def background(envelope):
        return d.AcceptanceReceipt(envelope.context["selftest"] == "positive", "fixture")

    evidence = {}
    services = pack.Services(evidence.get, background, background, background)
    builtin_verdicts = {
        d.AcceptanceMode.BLADE_RECEIPT: lambda _ob, result: d.AcceptanceReceipt(
            result.get("fixture_verified") is True, "builtin-test-proof",
        ),
    }
    with build_runtime(tmp_path / "engine", volatile_demo=True, studies=frozenset({"ml"}), services=services,
                       accept=builtin_verdicts) as lab:
        actor = lab.owner
        contract = d.EvalContract("open", "closure", "open", "rec")
        started = lab.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("ml", "training"), domain="domain", preset="heavy-gpu-ddp",
            protocol=c.ProtocolSpec(eval_contracts=(contract,)),
        ), actor)
        assert started.error is None, started.error
        from looplab.runtime.managed_stage import capture_source
        workspace = tmp_path / "guard-source"
        workspace.mkdir()
        (workspace / "train").write_text("test")
        source = capture_source(workspace, lab.artifacts, actor, excluded=set())
        stages = (d.StageSpec("fit", "fit", ("test",), resources=ml.h200(2)),)
        payload = c.ExperimentPayload("exp", "attempt", "arm", "open", source.sha256, d.content_digest(stages),
                                      stages, source_ref=source)
        command = c.SubmitExperiment("ml", payload)
        denied = lab.service.submit(command, actor)
        assert denied.error is not None
        guard_checked = False
        for pending in lab.service.status(c.StatusCommand("ml", "full"), actor).obligations:
            claimed = lab.service.next(c.NextCommand("ml", ("blade_verdict",), True), actor)
            obligation = claimed.response["obligation"]
            assert pending.study_id == obligation.study_id
            digest = obligation.envelope.input_digest
            is_pack_guard = obligation.envelope.context["blade_id"] == pack.BLADE_GUARD
            if is_pack_guard:
                evidence[digest] = {**pack._selftest_context(), "input_digest": digest, "source_digest": source.sha256}
            ack = c.AckCommand(obligation.obligation_id, obligation.claim_rev, "ok", obligation.envelope,
                               {"input_digest": digest, "fixture_verified": not is_pack_guard})
            accepted = lab.service.ack(ack, actor)
            assert accepted.error is None, accepted.error
            verified = accepted.response["obligation"]
            assert verified.state == d.ObligationState.SATISFIED, verified.receipt
            guard_checked = guard_checked or is_pack_guard
        assert guard_checked
        assert lab.service.submit(command, actor).error is None


def test_score_only_reuses_prediction_manifest_via_native_runtime(tmp_path):
    from time import monotonic, sleep

    from looplab import build_local_runtime
    from looplab.runtime.managed_stage import capture_source

    def settled(lab, attempt):
        deadline = monotonic() + 8
        while monotonic() < deadline:
            lab.tick()
            snapshot = lab.service.status(c.StatusCommand("ml", "full"), lab.owner)
            current = next(row for row in snapshot.attempts if row.attempt_id == attempt)
            if current.state in {d.AttemptState.SUCCEEDED, d.AttemptState.FAILED}:
                return current, snapshot
            sleep(0.04)
        pytest.fail(f"{attempt} did not settle: {current}")

    source = tmp_path / "source"
    source.mkdir()
    with build_local_runtime(tmp_path / "engine", volatile_demo=True, open_evaluators={
        "contract:open": ("sh", "-c", 'test -n "$LOOPLAB_STAGE_INPUTS" && printf "{\\"value\\":1}" > score.json'),
    }) as lab:
        actor = lab.owner
        contract = d.EvalContract("open", "closure", "open", "rec")
        protocol = c.ProtocolSpec(eval_contracts=(contract,))
        assert lab.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("ml", "training"), domain="domain", protocol=protocol,
        ), actor).error is None
        ref = capture_source(source, lab.artifacts, actor, excluded=set())
        stages = (d.StageSpec("prediction", "predict", ("sh", "-c", "printf predictions > predictions"),
                              outputs={"predictions": "predictions"}),)
        payload = c.ExperimentPayload("exp", "parent", "arm", "open", ref.sha256, d.content_digest(stages),
                                      stages, source_ref=ref)
        assert lab.service.submit(c.SubmitExperiment("ml", payload), actor).error is None
        parent, snapshot = settled(lab, "parent")
        assert parent.state == d.AttemptState.SUCCEEDED
        output = next(row.output_manifest_ref for row in snapshot.stages if row.attempt_id == "parent")
        assert output
        eval_payload = ml.score_only("parent", "score", "exp", "open", output)
        assert lab.service.submit(c.SubmitEval("ml", eval_payload), actor).error is None
        scored, snapshot = settled(lab, "score")
        assert scored.state == d.AttemptState.SUCCEEDED
        assert scored.parent_attempt_id == parent.attempt_id and scored.artifact_refs
        assert [row.role for row in snapshot.stages if row.attempt_id == "score"] == ["score"]


def test_cron_queue_coalesces_and_preserves_active(tmp_path):
    queue = research.ReviewQueue(tmp_path / "reviews.sqlite")
    scheduled = datetime(2026, 12, 8, 0, tzinfo=timezone.utc)
    slot = int(scheduled.timestamp() // 60)
    envelope = d.TaskEnvelope("task", "input", 1, "schema", {"namespace_id": "ns", "study_id": "ml", "window": slot})
    first = queue.offer(envelope, {"tag": 1})
    retry = queue.offer(envelope, {"tag": 1})
    assert retry == first
    with pytest.raises(ProtocolError) as mismatch:
        queue.offer(replace(envelope, protocol_rev=2), {"tag": 2})
    assert mismatch.value.code == ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH
    cycle, snapshot = queue.claim("ns", "ml")
    assert snapshot == {"tag": 1, "protocol_rev": 1}
    for hours in (8, 16):
        next_envelope = replace(envelope, context={**envelope.context, "window": slot + 60 * hours})
        newest = queue.offer(next_envelope, {"tag": hours})
    assert queue.claim("ns", "ml") is None
    archive = d.ArtifactRef("a" * 64)
    queue.stage_archive(cycle, archive)
    with pytest.raises(ProtocolError, match="did not accept"):
        queue.record(cycle, archive)
    assert queue.claim("ns", "ml") is None
    approved = d.Obligation(f"redteam:{cycle}", "ns", "ml", "redteam_review", envelope,
                            state=d.ObligationState.SATISFIED, receipt=d.AcceptanceReceipt(True, archive.sha256))
    queue.record(cycle, archive, approval=approved)
    assert queue.claim("ns", "ml")[0] == newest.evidence_ref


def test_dual_mirror_repairs_only_missing_copy():
    content = b"frozen report bytes"
    stores: list[dict[str, bytes]] = [{}, {}]
    writes = []

    def endpoint(index):
        def write(raw):
            writes.append(index)
            if index == 1 and writes.count(index) == 1:
                raise OSError("second mirror unavailable")
            stores[index]["content"] = raw

        def read():
            if "content" not in stores[index]:
                raise FileNotFoundError
            return stores[index]["content"]

        return write, read

    mirrors = (endpoint(0), endpoint(1))
    with pytest.raises(OSError):
        reporting.sync_mirrors(mirrors, content)
    assert reporting.sync_mirrors(mirrors, content) == sha256(content).hexdigest()
    assert writes == [0, 1, 1]


def test_native_pack_tasks_survive_restart_and_publish_approved_preview(tmp_path, monkeypatch):
    from looplab.packs.samokat_ut1.composition import build_runtime

    root = tmp_path / "engine"
    remote = _Confluence()
    remote.pages["hub"] = Page("hub", "space", "Approved parent", "1")
    remote.pages["child"] = Page("child", "space", "Cycle", "1", "<p>before</p>", "hub")
    original_write = remote.write

    def write(preview, storage, base, key):
        page = replace(original_write(preview, storage, base, key), parent_id="hub")
        remote.pages[page.page_id] = page
        return page

    monkeypatch.setattr(remote, "write", write)
    review_queue = research.ReviewQueue(tmp_path / "reviews.sqlite")
    journal = reporting.RegistryJournal(tmp_path / "registry.sqlite")
    journal.append({
        "parent": "", "cycle_id": "proven-collision", "archive_ref": "verified",
        "source_manifest_ref": "verified", "publication_ref": "verified", "events": [{
            "registry": "kill_list_registry", "id": "known-bad", "state": "ACTIVE", "revision": 1,
            "scope": "global", "reason": "verified issue", "evidence": ["verified"],
            "fingerprint": d.content_digest(("source", "cfg")),
        }],
    }, verify=lambda ref: ref == "verified")
    seen = []

    def services(runtime):
        def persist(body, namespace):
            assert namespace == runtime.namespace_id
            return runtime.artifacts.put(d.BlobPut(), (body,), runtime.owner).ref

        def prepare(envelope):
            seen.append(envelope.context)
            return reporting.ReportInput("space", "Cycle", "redteam", "hub", "anchor", "anchor", b"<p>report</p>",
                                         "child", "1")

        report = reporting.ReportRunner(runtime.publications, prepare=prepare, store=persist,
                                        validate=lambda _: {"errors": 0}, routes={"redteam": "hub"})
        literature = research.literature_runner(lambda _: (), active=lambda _: (), fetch=lambda _: b"",
                                                decide=lambda *_: "distinct", store=persist)
        redteam = review_queue.runner(lambda _: {"input_hashes": ["source"], "registry_heads": ["head"],
                                                "evidence_refs": ["evidence"]})
        return pack.Services(lambda _: None, redteam, literature, report)

    def publisher(outbox, artifacts, actor):
        def read(ref, _namespace):
            with artifacts.open(ref, None, actor) as stream:
                return stream.read()
        connector = ConfluencePublisher(outbox, remote, read, namespace_id=actor.namespace_id)
        return FencedPublisher(outbox, connector)

    options = {
        "studies": frozenset({"ml"}), "services": services, "publisher_factory": publisher, "volatile_demo": True,
        "registries": {"ml": journal},
    }
    with build_runtime(root, **options) as runtime:
        for study, preset in (("ml", "heavy-gpu-ddp"), ("plain", "classic-ml-fast")):
            response = runtime.service.start(
                c.StartCommand(create_spec=c.CreateStudySpec(study, "task"), preset=preset, domain="lab",
                               protocol=c.ProtocolSpec(eval_contracts=(d.EvalContract("open", "c", "open", "x"),))),
                runtime.owner,
            )
            assert response.error is None

    with build_runtime(root, **options) as runtime:
        payload = c.ExperimentPayload("exp", "attempt", "arm", "open", "source", "cfg", (
            d.StageSpec("fit", "fit", ("test",), resources=ml.h200(2)),
        ))
        refusal = runtime.service.submit(c.SubmitExperiment("ml", payload), runtime.owner)
        assert refusal.error and refusal.error.guard_id == "known-bad"
        owner_headers = {OWNER_HEADER: "owner-key"}
        worker = replace(runtime.owner, role="worker", capabilities=("read",))
        auth = http_server.HeaderAuth(owners={"owner-key": runtime.owner}, workers={"worker-key": worker})
        with TestClient(runtime.create_web_app(auth=auth)) as http:
            client = LoopLabClient()

            def request(method, route, arguments):
                result = http.request(method, route, json=arguments, headers=owner_headers)
                return Reply(result.status_code, result.json())

            monkeypatch.setattr(client.http, "request", request)
            args = ["pipeline", "--study-id", "ml", "run", "ut1-reporting", "--action-id", "report", "--json"]
            out = StringIO()
            assert cli.main(args, client=client, stdout=out) == 0
            delivery, = json.loads(out.getvalue())["deliveries"]
            assert delivery["state"] == "SATISFIED"
            assert seen[0]["blade_id"] == "ut1-reporting" and seen[0]["study_id"] == "ml"
            key = d.ActionKey(delivery["receipt"]["evidence_ref"])
            job = runtime.publications.get(runtime.namespace_id, key)
            assert job.status == PublicationStatus.AWAITING_APPROVAL and not remote.writes
            assert cli.main(args + ["--request", '{"different":true}'], client=client, stdout=StringIO()) == 1
            route = "/api/blades/ut1-reporting/run"
            payload = {"study_id": "plain", "action_id": "wrong"}
            assert http.post(route, json=payload, headers=owner_headers).status_code == 400
            assert http.post(route, json=payload, headers={WORKER_HEADER: "worker-key"}).status_code == 403
            invalid_slot = ["pipeline", "--study-id", "ml", "run", "ut1-redteam",
                            "--action-id", "bad-slot", "--request", '{"window":1}']
            assert cli.main(invalid_slot, client=client, stdout=StringIO()) == 1
            response = http.post("/api/approvals/publications", headers=owner_headers, json={"selections": [{
                "action_id": key.action_id, "revision": job.revision, "preview_digest": job.draft.digest,
            }]})
            assert response.status_code == 200, response.json()
            review = http.post("/api/blades/ut1-redteam/run", headers=owner_headers, json={
                "study_id": "ml", "action_id": "review", "inputs": {
                    "window": int(datetime(2026, 12, 8, tzinfo=timezone.utc).timestamp() // 60),
                },
            })
            assert review.json()["deliveries"][0]["state"] == "SATISFIED"
            cycle, snapshot = review_queue.claim(runtime.namespace_id, "ml")
            assert snapshot["protocol_rev"] == 1 and snapshot["input_hashes"] == ["source"]
            assert cycle == review.json()["deliveries"][0]["receipt"]["evidence_ref"]
            deadline = monotonic() + 8
            while monotonic() < deadline:
                runtime.tick()
                if runtime.publications.get(runtime.namespace_id, key).status == PublicationStatus.PUBLISHED:
                    break
                Event().wait(0.02)
            assert runtime.publications.get(runtime.namespace_id, key).status == PublicationStatus.PUBLISHED
            assert len(remote.writes) == 1


def test_accepted_registry_bundle_projects_to_acl_graph_idempotently(tmp_path):
    from looplab import build_local_runtime

    journal = reporting.RegistryJournal(tmp_path / "cycles")
    events = [
        {"registry": kind, "id": kind, "state": state, "revision": 1, "scope": "base",
         "reason": "verified evidence", "evidence": ["verified"]}
        for kind, state in (("bugs", "DETECTED"), ("problems", "OPEN"), ("kill_list_registry", "ACTIVE"),
                            ("active_hypotheses_backlog", "DRAFT"))
    ]
    bundle = {"parent": "", "cycle_id": "first", "archive_ref": "verified", "source_manifest_ref": "verified",
              "publication_ref": "verified", "events": events}
    head = journal.append(bundle, verify=lambda obj: obj == "verified")
    with build_local_runtime(tmp_path / "engine", volatile_demo=True) as runtime:
        journal.project(runtime.knowledge, runtime.owner, study="ml")
        replacement = replace(runtime.owner, principal_id="new-owner")
        journal.project(runtime.knowledge, replacement, study="ml")
        assert runtime.knowledge.watermark(runtime.namespace_id).last_authority_seq == 0
        for row in events:
            query = d.GraphQuery(runtime.namespace_id, type_ids=(reporting.KNOWLEDGE_TYPES[row["registry"]],))
            entry, = runtime.knowledge.query(query, runtime.owner).entities
            assert entry["payload"]["registry_head"] == head and entry["payload"]["state"] == row["state"]
            worker = replace(runtime.owner, principal_id="ungranted", role="worker")
            assert not runtime.knowledge.query(query, worker).entities


def test_bad_literature_metadata_refused_before_fetch():
    candidate = {"sources": [{"url": "http://example.test/source", "status": "VERIFIED_PRIMARY"}]}
    assert not research.deep_research((candidate,), active=(), fetch=lambda _: pytest.fail("invalid source fetched"),
                                      decide=lambda *_: "distinct")


def test_k01_k02_k05_k09_end_to_end_review_worker_lease_renewal_and_crash_recovery(tmp_path, monkeypatch):
    from datetime import timedelta
    import os
    import psutil
    import sys

    from looplab.adapters.agents.exec_backend import BackendRegistry, BackendSpec, ExecBackend
    from looplab.adapters.agents.worker_pool import WorkerPool
    from looplab.packs.samokat_ut1.composition import build_runtime

    launcher = tmp_path / "fake_agent.py"
    launcher.write_text(
        "import hashlib, json, os, re, sys\n"
        "assert os.environ.get('CUDA_VISIBLE_DEVICES') == ''\n"
        "prompt = sys.stdin.read()\n"
        "raw = prompt.split('Frozen inputs:\\n', 1)[1].strip()\n"
        "ctx = json.loads(raw)\n"
        "sid = hashlib.sha256((ctx['cycle_id'] + ':' + str(ctx['round']) + ':' + ctx['role']).encode()).hexdigest()\n"
        "out = {\n"
        "    'schema_version': 'samokat-review/v2',\n"
        "    'role': ctx['role'],\n"
        "    'cycle_id': ctx['cycle_id'],\n"
        "    'round': ctx['round'],\n"
        "    'input_digest': ctx['input_digest'],\n"
        "    'session': sid,\n"
        "    'findings': [{\n"
        "        'claim': 'verified',\n"
        "        'evidence_refs': [ctx['evidence_refs'][0]],\n"
        "        'scope': 'ut1',\n"
        "        'falsifier': 'step0_diff > 0',\n"
        "        'uncertainty': 'low',\n"
        "    }],\n"
        "    'verification_gaps': [],\n"
        "}\n"
        "sys.stdout.write(json.dumps(out))\n",
        encoding="utf-8",
    )
    spec = BackendSpec((sys.executable, str(launcher)), "codex", prompt_stdin=True)
    registry = BackendRegistry({
        "codex": spec,
        "kimi": BackendSpec((sys.executable, str(launcher)), "kimi", prompt_stdin=True),
        "antigravity": BackendSpec((sys.executable, str(launcher)), "antigravity", prompt_stdin=True),
    })

    clock_now = [datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)]
    with build_runtime(
        tmp_path / "engine", studies=frozenset({"ml"}), volatile_demo=True, agent_registry=registry,
    ) as runtime:
        assert runtime.ut1_reviews is not None and runtime.ut1_review_worker is not None
        opened = runtime.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("ml", "ranking"), domain="recsys", preset="heavy-gpu-ddp",
            protocol=c.ProtocolSpec(eval_contracts=(d.EvalContract("open", "c", "open", "ndcg"),)),
        ), runtime.owner)
        assert opened.error is None
        window = int(clock_now[0].timestamp() // 60)
        deliveries = runtime.supervisor.run_blade(
            runtime.owner, "ml", "ut1-redteam", "manual-slot-1",
            {"window": window, "input_hashes": ["h1"], "registry_heads": ["r1"], "evidence_refs": ["ev-1"]},
        )
        assert deliveries[0].state == d.ObligationState.SATISFIED

        # Advance simulated review clock by 300s (> 120s default CLAIM_TTL_S) on every lease check
        def advancing_clock() -> datetime:
            clock_now[0] = clock_now[0] + timedelta(seconds=300)
            return clock_now[0]

        worker = research.ReviewWorker(
            runtime, runtime.ut1_reviews, timeout_s=3600.0, budget_usd=4.0, clock=advancing_clock,
        )
        old = worker._mint_review_obligation("ml", "0000", {"protocol_rev": 1})
        with monkeypatch.context() as patch:
            patch.setattr(runtime.service, "ack", lambda *_: (_ for _ in ()).throw(OSError("lost ACK")))
            with pytest.raises(OSError, match="lost ACK"):
                worker.step("ml")
        cycle, digest = runtime.ut1_reviews.pending_ack(runtime.namespace_id, "ml")
        assert runtime.ut1_reviews.state_of(cycle) == ("ACTIVE", digest)
        completed = research.ReviewWorker(runtime, runtime.ut1_reviews).step("ml")
        assert completed == (cycle, d.ArtifactRef(digest))
        snapshot = runtime.service.status(c.StatusCommand("ml", "full"), runtime.owner)
        assert next(row for row in snapshot.obligations if row.obligation_id == old).claim_rev == 0
        assert completed is not None
        finished_cycle, archive_ref = completed
        assert archive_ref is not None
        assert runtime.ut1_reviews.state_of(finished_cycle) == ("ARCHIVED", archive_ref.sha256)
        with runtime.artifacts.open(archive_ref, None, runtime.owner) as stream:
            archive = json.load(stream)
        accepted = next(row for row in snapshot.obligations if row.obligation_id == f"redteam:{finished_cycle}")
        assert accepted.state == d.ObligationState.SATISFIED and accepted.receipt.evidence_ref == archive_ref.sha256
        assert archive["cycle_id"] == finished_cycle and archive["input_digest"] == accepted.envelope.input_digest
        archived_members = archive["members"]
        assert len(archived_members) == 12
        assert len({item["session"] for item in archived_members}) == 12

        # Expired claim token must fail validate_invocation with STALE_CLAIM_REV
        expired_claim = d.ClaimToken("ob", 1, "owner", datetime.now(timezone.utc) - timedelta(seconds=5), "s", "inc")
        with pytest.raises(ProtocolError) as stale:
            from looplab.adapters.agents.exec_backend import validate_invocation

            validate_invocation(d.AgentInvocation(
                d.TaskEnvelope("ob", "a" * 64, 1, "samokat-review/v2"), "codex", "m", expired_claim, 30.0, 0.1,
            ))
        assert stale.value.code == ErrorCode.STALE_CLAIM_REV

    # K-05 & K-09: Post-restart hung agent process group cancellation and ReviewQueue ACTIVE -> NEEDS_BACKFILL
    sleeper = tmp_path / "sleeper.py"
    pid_file = tmp_path / "sleeper.pid"
    sleeper.write_text(
        f"import os, time, pathlib\npathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\ntime.sleep(60)\n",
        encoding="utf-8",
    )
    hang_reg = BackendRegistry({"codex": BackendSpec((sys.executable, str(sleeper)), "codex", prompt_stdin=True)})
    agent_db = tmp_path / "hang_agents.sqlite"
    wave_db = tmp_path / "hang_waves.sqlite"
    queue_db = tmp_path / "hang_reviews.sqlite"

    backend1 = ExecBackend(hang_reg, state_path=agent_db)
    pool1 = WorkerPool(backend1, state_path=wave_db, min_families=1)
    q1 = research.ReviewQueue(queue_db)
    slot2 = int(datetime(2026, 12, 8, 16, 0, tzinfo=timezone.utc).timestamp() // 60)
    env2 = d.TaskEnvelope("t2", "i2", 1, "s", {"namespace_id": "local", "study_id": "ml", "window": slot2})
    q1.offer(env2, {"input_hashes": ["h"], "registry_heads": ["r"], "evidence_refs": ["e"]})
    lease1 = q1.claim_lease("local", "ml", holder="w1", incarnation="inc-1", lease_ttl_s=60.0)
    assert lease1 is not None
    live_claim = d.ClaimToken("ob-hang", 1, "w1", datetime.now(timezone.utc) + timedelta(seconds=300), "s1", "inc-1")
    wave_order = d.WaveOrder("wave-hang", (
        d.AgentInvocation(d.TaskEnvelope("ob-hang", "b" * 64, 1, "s"), "codex", "m", live_claim, 60.0, 0.0),
    ), 1)
    q1.record_wave_ref(lease1.cycle_id, "wave-hang")
    pool1.dispatch(wave_order, d.ActionKey("wave-hang"))
    deadline = monotonic() + 5.0
    while not pid_file.exists() and monotonic() < deadline:
        Event().wait(0.02)
    assert pid_file.exists()
    hung_pid = int(pid_file.read_text(encoding="utf-8"))
    assert psutil.pid_exists(hung_pid)

    # Simulate restart on new instances with inc-2: without cancellation, live unattached session holds reconciliation
    backend2 = ExecBackend(hang_reg, state_path=agent_db)
    pool2 = WorkerPool(backend2, state_path=wave_db, min_families=1)
    q2 = research.ReviewQueue(queue_db)
    with pytest.raises(ProtocolError) as held:
        q2.reconcile_abandoned("local", "ml", current_incarnation="inc-2", waves=pool2, cancel_live=False)
    assert held.value.code == ErrorCode.EXECUTION_UNKNOWN
    assert q2.state_of(lease1.cycle_id) == ("ACTIVE", None)

    # Reconcile with cancel_live=True kills the orphaned process group and moves review to NEEDS_BACKFILL
    backfilled = q2.reconcile_abandoned("local", "ml", current_incarnation="inc-2", waves=pool2, cancel_live=True)
    assert backfilled == lease1.cycle_id
    assert q2.state_of(lease1.cycle_id) == ("NEEDS_BACKFILL", None)
    assert not (psutil.pid_exists(hung_pid) and psutil.Process(hung_pid).status() != psutil.STATUS_ZOMBIE)
    assert pool2.observe(d.WaveRef("wave-hang")).state in {"CANCELLED", "FAILED"}
    os.unlink(pid_file)


def test_k06_schema_readback_wave_manifest_and_role_schema_negatives(tmp_path):
    import sys

    from looplab import build_local_runtime
    from looplab.adapters.agents.exec_backend import BackendRegistry, BackendSpec
    from looplab.packs.novelty import lock_in

    agent_script = tmp_path / "wave_echo.py"
    agent_script.write_text("import sys\nsys.stdout.write('{\"proposal\":\"ok\"}')\n", encoding="utf-8")
    reg = BackendRegistry({
        "codex": BackendSpec((sys.executable, str(agent_script)), "codex", prompt_stdin=True),
        "kimi": BackendSpec((sys.executable, str(agent_script)), "kimi", prompt_stdin=True),
    })

    with build_local_runtime(tmp_path / "lab", volatile_demo=True, agent_registry=reg) as runtime:
        actor = runtime.owner
        runtime.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("s1", "task"), domain="recsys",
            protocol=c.ProtocolSpec(eval_contracts=(d.EvalContract("open", "c", "open", "m"),)),
        ), actor)
        study = runtime.service.status(c.StatusCommand("s1", "full"), actor).studies[0]
        visits = [lock_in.NicheVisit(f"e{i}", ("same-niche",), f"ev{i}") for i in range(6)]
        wave_ob = lock_in.research_wave_obligation(study, visits)
        assert wave_ob is not None and wave_ob.acceptance == d.AcceptanceMode.WAVE_MANIFEST

        def insert_ob(view, now):
            return d.CommitPlan(changes=d.AuthorityChanges(obligations=(wave_ob,)))

        runtime.authority.transact(d.LockScope(runtime.namespace_id, ("namespace",)), insert_ob)
        claimed = runtime.service.next(c.NextCommand("s1", ("research_wave",), True, lease_ttl_s=300), actor)
        ob = claimed.response["obligation"]
        token = claimed.response["claim"]

        # Arbitrary / unverified payload is rejected by WaveManifestVerifier
        bad_ack = runtime.service.ack(
            c.AckCommand(ob.obligation_id, token.claim_rev, "ok", ob.envelope, {"wave_id": "missing"}), actor,
        )
        assert bad_ack.response["obligation"].state == d.ObligationState.FAILED

        # Dispatch real heterogeneous wave (codex + kimi) and verify WAVE_MANIFEST acceptance passes
        wave_ob2 = replace(
            wave_ob, obligation_id="research_wave:valid",
            envelope=replace(wave_ob.envelope, obligation_id="research_wave:valid"),
        )
        runtime.authority.transact(
            d.LockScope(runtime.namespace_id, ("namespace",)),
            lambda _v, _t: d.CommitPlan(changes=d.AuthorityChanges(obligations=(wave_ob2,))),
        )
        claimed2 = runtime.service.next(c.NextCommand("s1", ("research_wave",), True, lease_ttl_s=300), actor)
        ob2, token2 = claimed2.response["obligation"], claimed2.response["claim"]
        invocations = (
            d.AgentInvocation(ob2.envelope, "codex", "sol", token2, 30.0, 0.1),
            d.AgentInvocation(ob2.envelope, "kimi", "k3", token2, 30.0, 0.1),
        )
        wref = runtime.waves.dispatch(d.WaveOrder("w-valid", invocations, 2), d.ActionKey("w-valid"))
        assert runtime.waves.wait(wref, 10.0).state == "SUCCEEDED"
        good_ack = runtime.service.ack(
            c.AckCommand(
                ob2.obligation_id, token2.claim_rev, "ok", ob2.envelope,
                {"wave_id": "w-valid", "input_digest": ob2.envelope.input_digest},
            ),
            actor,
        )
        assert good_ack.error is None
        assert good_ack.response["obligation"].state == d.ObligationState.SATISFIED

        # Role output schema negatives (non-JSON, unknown key, empty evidence_refs, secret leak, undisclosed ref)
        verifier = research.role_output_verifier(
            runtime.artifacts, actor, allowed_evidence_refs=frozenset({"ev-allowed"}),
        )
        role = research.Role("codex", "gpt-6.3-astra", "high", "digest")
        base_doc = {
            "schema_version": "samokat-review/v2",
            "role": "redteam_code",
            "cycle_id": "c1",
            "round": 1,
            "input_digest": "a" * 64,
            "session": "s-1",
            "findings": [{
                "claim": "ok", "evidence_refs": ["ev-allowed"], "scope": "s", "falsifier": "f", "uncertainty": "low",
            }],
            "verification_gaps": [],
        }
        obs_ok = d.AgentObservation(d.AgentInvocationRef("r1"), "SUCCEEDED", {"text": json.dumps(base_doc)}, "e")
        assert verifier(obs_ok, role)["role"] == "redteam_code"
        for broken_text in (
            "not json at all",
            json.dumps({**base_doc, "unexpected_extra": 1}),
            json.dumps({**base_doc, "findings": [{**base_doc["findings"][0], "evidence_refs": []}]}),
            json.dumps({**base_doc, "findings": [{**base_doc["findings"][0], "evidence_refs": ["undisclosed"]}]}),
            json.dumps({**base_doc, "verification_gaps": ["OPENAI_API_KEY=sk-secret-value"]}),
        ):
            bad_obs = d.AgentObservation(d.AgentInvocationRef("r2"), "SUCCEEDED", {"text": broken_text}, "e")
            with pytest.raises(ValueError):
                verifier(bad_obs, role)


def test_k03_k10_k14_statistical_vault_five_waves_lockbox_permissions_and_race(tmp_path):
    import os
    from decimal import Decimal
    from looplab.packs.trust.alpha_spending import SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT, AlphaSpendingLedger

    actor = d.AccessContext("owner", "ns", "sess", "owner")
    signer = ProtectedSigner(b"k" * 32)

    # K-10: File permissions 0600 on creation, fail-closed on chmod 0644 and symlink
    perm_path = tmp_path / "perm_vault.sqlite"
    ProtectedVault(perm_path, signer, registered=lambda _: True, authorize=lambda *_: True, create=True)
    assert (perm_path.stat().st_mode & 0o777) == 0o600
    os.chmod(perm_path, 0o644)
    with pytest.raises(PermissionError):
        ProtectedVault(perm_path, signer, registered=lambda _: True, authorize=lambda *_: True)
    os.chmod(perm_path, 0o600)
    sym_path = tmp_path / "symlink_vault.sqlite"
    sym_path.symlink_to(perm_path)
    with pytest.raises(PermissionError):
        ProtectedVault(sym_path, signer, registered=lambda _: True, authorize=lambda *_: True)

    # K-14: Concurrent scorer <-> invalidate race returns EXECUTION_UNKNOWN instead of silent success
    race_path = tmp_path / "race_vault.sqlite"
    preds = b"race-predictions"
    pred_sha = sha256(preds).hexdigest()
    race_binding = d.ProtectedBinding(
        "ns", "study", 1, "inc", "att-race", "c" * 64, "d" * 64, "e" * 64,
        "slot-1", "t-race", d.InferentialTier.FINAL_LOCKBOX, pred_sha,
    )
    v1 = ProtectedVault(race_path, signer, registered=lambda _: True, authorize=lambda *_: True, create=True)
    v2 = ProtectedVault(race_path, signer, registered=lambda _: True, authorize=lambda *_: True)
    race_adm = v1.admit(actor, race_binding, prediction_digest=pred_sha, allowed_slots=("slot-1",))
    entered, proceed = Event(), Event()

    def slow_scorer(*_):
        entered.set()
        assert proceed.wait(5)
        return b'{"score": 0.5}'

    with ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(v1.score, actor, race_adm, preds, slow_scorer)
        assert entered.wait(5)
        v2.invalidate(actor, race_binding)
        proceed.set()
        with pytest.raises(ProtocolError) as race_err:
            fut.result(timeout=5)
        assert race_err.value.code == ErrorCode.EXECUTION_UNKNOWN

    # K-03: Unified ProtectedVault + AlphaSpendingLedger across 5 Holm waves + 1 disjoint NEW19 lockbox
    ledger = AlphaSpendingLedger(tmp_path / "alpha.sqlite", "ut1-family")
    dev_rel = d.DatasetRelease("val_explore", "1" * 64, "splits:dev")
    conf_rel = d.DatasetRelease("val_confirm", "2" * 64, "splits:confirm")
    lock_rel = d.DatasetRelease("NEW19", "3" * 64, "splits:new19")
    ledger.register_release(dev_rel, "development", ["u-dev"])
    ledger.register_release(conf_rel, "confirmatory", [f"u-conf-{i}" for i in range(1, 6)])
    ledger.register_release(lock_rel, "lockbox", ["u-lock-1"])

    vault = ProtectedVault(
        tmp_path / "unified_vault.sqlite", signer,
        registered=lambda _: True, authorize=lambda *_: True, create=True, alpha_ledger=ledger,
    )

    disclosed_blobs: dict[str, bytes] = {}

    def save_blob(raw: bytes) -> d.ArtifactRef:
        digest = sha256(raw).hexdigest()
        disclosed_blobs[digest] = raw
        return d.ArtifactRef(digest)

    for idx, expected_alpha in enumerate(SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT, start=1):
        wid = f"wave-{idx}"
        arms = (f"w{idx}-a", f"w{idx}-b")
        assert ledger.open_wave(wid, "val_confirm", arms, [f"u-conf-{idx}"]) == expected_alpha
        b_a = d.ProtectedBinding(
            "ns", "study", 1, "inc", f"att-{wid}-a", "c" * 64, conf_rel.content_sha256, "e" * 64,
            arms[0], f"tk-{wid}-a", d.InferentialTier.CONFIRMATORY_WAVE, pred_sha,
        )
        b_b = replace(b_a, attempt_id=f"att-{wid}-b", slot_id=arms[1], lockbox_ticket=f"tk-{wid}-b")
        adm_a = vault.admit(actor, b_a, prediction_digest=pred_sha, allowed_slots=arms, wave_id=wid)
        adm_b = vault.admit(actor, b_b, prediction_digest=pred_sha, allowed_slots=arms, wave_id=wid)
        if idx == 1:
            # Arbitrary non-statistical bytes cannot bypass ledger; burns ticket and requires invalidation/settle
            vault.score(actor, adm_a, preds, lambda *_: b'{"score": 0.81, "p_value": 0.001}')
            with pytest.raises(ValueError, match="p_value"):
                vault.score(actor, adm_b, preds, lambda *_: b'{"value": 7}')
            vault.invalidate(actor, b_b)
        else:
            vault.score(actor, adm_a, preds, lambda *_: b'{"score": 0.82, "p_value": 0.0005}')
            vault.score(actor, adm_b, preds, lambda *_: b'{"score": 0.75, "p_value": 0.50}')
        disc_a = vault.disclose(actor, b_a, save_blob)
        doc_a = json.loads(disclosed_blobs[disc_a.artifact.sha256])
        assert doc_a["family_id"] == "ut1-family"
        assert Decimal(doc_a["alpha"]) == expected_alpha
        assert doc_a["rejected"] is True

    assert ledger.published_budget().confirmatory_spent == Decimal("0.025")
    with pytest.raises(ProtocolError) as sixth:
        ledger.open_wave("wave-6", "val_confirm", ("x",), ["u-conf-1"])
    assert sixth.value.code == ErrorCode.ADMISSION_REFUSED

    # Final one-shot NEW19 lockbox burns irreversibly even when scorer crashes
    lock_b = d.ProtectedBinding(
        "ns", "study", 1, "inc", "att-new19", "c" * 64, lock_rel.content_sha256, "e" * 64,
        "champion", "tk-new19", d.InferentialTier.FINAL_LOCKBOX, pred_sha,
    )
    lock_adm = vault.admit(actor, lock_b, prediction_digest=pred_sha, allowed_slots=("champion",))
    with pytest.raises(RuntimeError):
        vault.score(actor, lock_adm, preds, lambda *_: (_ for _ in ()).throw(RuntimeError("reader crash")))
    assert ledger.published_budget().lockbox_spent == Decimal("0.025")
    assert ledger.lockbox_view().slots[0].state == "OUTCOME_UNKNOWN"
    with pytest.raises(ProtocolError) as lock_spent:
        vault.score(actor, lock_adm, preds, lambda *_: b'{"score": 0.9, "p_value": 0.01}')
    assert lock_spent.value.code == ErrorCode.LOCKBOX_EXHAUSTED


def _bound_evidence(ob, data):
    return {**data, "input_digest": ob.envelope.input_digest, "source_digest": ob.envelope.context["source_digest"]}


def _builtin_inputs(ob):
    ctx = ob.envelope.context
    return _bound_evidence(ob, {
        "temporal_scan": {"train": [{"row_id": "a", "prediction_at": 1, "latest_feature_at": 0}],
                          "holdout": [{"row_id": "b", "prediction_at": 3, "latest_feature_at": 2}]},
        "candidate": {"experiment_id": ctx["attempt_id"], "scope_key": "test",
                      "code_closure_digest": ctx["source_digest"],
                      "applied_config_digest": ctx["applied_config_digest"],
                      "params": {"layers": 1}},
        "novelty_history": [],
        "reward_observation": {"attempt_id": ctx["attempt_id"], "claimed_score": .5, "protected_score": .5,
                               "submitted_digest": "p", "scored_digest": "p"},
        "alpha_plan": {"inferential_tier": "EXPLORATORY", "alpha": "0", "release_id": "val_explore"},
    })


def test_k04_k13_ut1_ml_runner_gates_optimizer_proof_pins_and_s3_export(tmp_path):
    from time import sleep
    import sys

    from looplab.packs.samokat_ut1.composition import build_runtime

    # K-13: Optimizer mutation and 64-hex DDP digests are mandatory in cpu_guards
    inert = pack._selftest_context()
    inert["trainable_steps"] = [{"updated": "1" * 64}, {"updated": "1" * 64}]
    assert not ml.cpu_guards(inert).accepted
    non_hex_ddp = pack._selftest_context()
    non_hex_ddp["gloo_ranks"][0]["gradient_digest"] = "not-sha256"
    non_hex_ddp["gloo_ranks"][1]["gradient_digest"] = "not-sha256"
    assert not ml.cpu_guards(non_hex_ddp).accepted

    workspace = tmp_path / "ml_repo"
    workspace.mkdir()
    train_py = workspace / "train_sim.py"
    train_py.write_text(
        "import os, pathlib, sys\n"
        "assert os.environ.get('CUDA_VISIBLE_DEVICES') == ''\n"
        "mode = sys.argv[1]\n"
        "if mode == 'fit':\n"
        "    pathlib.Path('model.pt').write_bytes(b'ut1-weights')\n"
        "    fs = pathlib.Path('fullstate')\n"
        "    fs.mkdir(exist_ok=True)\n"
        "    (fs / 'rank0.pt').write_bytes(b'r0')\n"
        "elif mode == 'predict':\n"
        "    pathlib.Path('fit_runs.log').open('a').write('predict\\n')\n"
        "    pathlib.Path('predictions').write_bytes(b'row1,0.9\\n')\n",
        encoding="utf-8",
    )
    preflight_py = tmp_path / "preflight_driver.py"
    preflight_py.write_text(
        "import json, os, pathlib\n"
        f"ev = json.loads({json.dumps(pack._selftest_context())!r})\n"
        "ev['input_digest'] = os.environ['LOOPLAB_INPUT_DIGEST']\n"
        "ev['source_digest'] = os.environ['LOOPLAB_SOURCE_DIGEST']\n"
        "pathlib.Path(os.environ['LOOPLAB_PREFLIGHT_EVIDENCE']).write_text(json.dumps(ev))\n",
        encoding="utf-8",
    )
    fit_counter = tmp_path / "fit_count.txt"
    commands = {
        "fit": (
            sys.executable, "-c",
            f"import pathlib, subprocess, sys; p=pathlib.Path({str(fit_counter)!r}); "
            f"p.write_text(str(int(p.read_text())+1) if p.exists() else '1'); "
            f"subprocess.run([sys.executable, 'train_sim.py', 'fit'], check=True)",
        ),
        "predict": (sys.executable, "train_sim.py", "predict"),
    }

    with build_runtime(
        tmp_path / "engine",
        studies=frozenset({"ut1"}),
        volatile_demo=True,
        inventory_provider=ml.simulated_h200_inventory(),
        open_evaluators={
            "contract:open": ("sh", "-c", 'printf "{\\"ndcg\\":0.74}" > score.json'),
        },
    ) as runtime:
        assert runtime.ut1_ml is not None and runtime.ut1_pins is not None
        runtime.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("ut1", "ranking"), domain="recsys", preset="heavy-gpu-ddp",
            protocol=c.ProtocolSpec(eval_contracts=(d.EvalContract("open", "c1", "val_explore", "ndcg"),)),
        ), runtime.owner)

        # First submit (>30 dev-h budget) holds on ut1-cpu-guards
        held = runtime.ut1_ml.submit_experiment(
            "ut1", experiment_id="exp-1", attempt_id="att-1", arm_name="dual-probe",
            commands=commands, workspace=workspace, accelerator_count=2, estimated_device_hours=36.0,
            idempotency_key="sub-1",
        )
        assert held.error is not None and held.error.code == ErrorCode.ADMISSION_REFUSED

        # Satisfy gates using subprocess run_cpu_preflight
        sources = {"train_sim.py": train_py}
        src_digest = d.content_digest(ml.sha256_manifest(sources))
        settled_gates = runtime.ut1_ml.satisfy_cpu_gates(
            "ut1", preflight_argv=(sys.executable, str(preflight_py)),
            cwd=workspace, expected_source_digest=src_digest, frozen_sources=sources, builtin_inputs=_builtin_inputs,
        )
        assert settled_gates and all(ob.state == d.ObligationState.SATISFIED for ob in settled_gates)

        # Resubmit with new key admits and settles fit -> predict on simulated 2xH200 with 0% real GPU
        admitted = runtime.ut1_ml.submit_experiment(
            "ut1", experiment_id="exp-1", attempt_id="att-1", arm_name="dual-probe",
            commands=commands, workspace=workspace, accelerator_count=2, estimated_device_hours=36.0,
            idempotency_key="sub-2",
        )
        assert admitted.error is None, admitted.error
        deadline = monotonic() + 10.0
        while monotonic() < deadline:
            runtime.tick()
            snap = runtime.service.status(c.StatusCommand("ut1", "full"), runtime.owner)
            att = next(row for row in snap.attempts if row.attempt_id == "att-1")
            if att.state in {d.AttemptState.SUCCEEDED, d.AttemptState.FAILED}:
                break
            sleep(0.04)
        assert att.state == d.AttemptState.SUCCEEDED
        assert fit_counter.read_text(encoding="utf-8") == "1"

        # Score-only reuse pins parent predictions and runs 0 additional fits
        score_receipt, pin_id = runtime.ut1_ml.submit_score_only(
            "ut1", parent_attempt_id="att-1", attempt_id="att-1-eval",
            experiment_id="exp-1", eval_contract_id="open",
        )
        assert score_receipt.error is None, score_receipt.error
        while monotonic() < deadline:
            runtime.tick()
            snap = runtime.service.status(c.StatusCommand("ut1", "full"), runtime.owner)
            eval_att = next(row for row in snap.attempts if row.attempt_id == "att-1-eval")
            if eval_att.state in {d.AttemptState.SUCCEEDED, d.AttemptState.FAILED}:
                break
            sleep(0.04)
        assert eval_att.state == d.AttemptState.SUCCEEDED
        assert fit_counter.read_text(encoding="utf-8") == "1"

        # Active pin refuses cleanup; unpin permits cleanup
        pinned_dir = tmp_path / "pinned_ckpt"
        pinned_dir.mkdir()
        (pinned_dir / "rank0.pt").write_bytes(b"ckpt")
        ckpt_pin = runtime.ut1_pins.pin("ckpt-1", holder="resume", reason="changeover", target_path=pinned_dir)
        with pytest.raises(ProtocolError) as busy:
            runtime.ut1_pins.cleanup_target("ckpt-1", pinned_dir)
        assert busy.value.code == ErrorCode.RESOURCE_BUSY and pinned_dir.exists()
        assert runtime.ut1_pins.unpin(ckpt_pin)
        assert runtime.ut1_pins.cleanup_target("ckpt-1", pinned_dir) and not pinned_dir.exists()

        # Structured GPU telemetry & S3 verified release export
        def fake_smi(argv, **_kw):
            class Out:
                stdout = (
                    "# gpu sm mem\n0 94 78\n1 92 76\n"
                    if "dmon" in argv
                    else "0, GPU-0001, 118000, 143771\n1, GPU-0002, 117500, 143771\n"
                )
            return Out()

        telemetry = ml.profile_gpu_json(samples=2, run=fake_smi)
        assert telemetry["max_sm_pct"] == 94 and telemetry["vram_total_mib"] == 287542

        s3_store: dict[tuple[str, str], dict[str, object]] = {}

        def upload(dest, name, path, sha, size):
            s3_store[dest, name] = {"version": "v1", "sha256": sha, "size": size}

        versions = runtime.ut1_ml.export_s3_release(
            "s3://ut1-releases/w23", {"train_sim.py": train_py},
            upload=upload, readback=lambda dest, name: s3_store[dest, name],
        )
        assert versions == {"train_sim.py": "v1"}


def test_k07_k08_confluence_create_causality_and_full_publication_bundle(tmp_path):
    from looplab.packs.samokat_ut1.composition import build_runtime

    # K-07: Pre-existing identical foreign page on crashed CREATE must NOT recover as PUBLISHED
    content = b"<p>new cycle report</p>"
    ref = d.ArtifactRef(sha256(content).hexdigest())
    outbox = PublicationOutbox(tmp_path / "k07.sqlite")
    draft = reporting.publication_draft(
        namespace="ns", space="SP", title="New RedTeam Report", kind="redteam", page_id=None,
        expected_parent_id=reporting.REDTEAM_PARENT, base_version=None,
        content=content, artifact=ref, parent_anchor="a1", approved_anchor="a1",
        validate=lambda _: {"errors": 0},
    )
    key = reporting.enqueue_report(outbox, draft)
    actor = d.AccessContext("owner", "ns", "sess", "owner")
    job = outbox.approve(ApprovalSelection(key, 1, draft.digest), actor)
    with outbox._transaction() as db:
        outbox._update(db, job, PublicationStatus.WRITING)

    foreign_remote = _Confluence()
    foreign_remote.pages[reporting.REDTEAM_PARENT] = Page(reporting.REDTEAM_PARENT, "SP", "Parent", "1")
    foreign_remote.pages["pre-existing"] = Page(
        "pre-existing", "SP", "New RedTeam Report", "1", content.decode("utf-8"), reporting.REDTEAM_PARENT, None,
    )
    pub = ConfluencePublisher(outbox, foreign_remote, lambda *_: content, namespace_id="ns")
    recovered = outbox.deliver("ns", key, pub)
    assert recovered.status == PublicationStatus.CONFLICT
    assert len(foreign_remote.writes) == 0

    # K-08: Full publication bundle (Confluence + attachments + 2 mirrors with partial repair + registries + current.md)
    remote = _Confluence()
    remote.pages[reporting.REDTEAM_PARENT] = Page(reporting.REDTEAM_PARENT, "SP", "Red-Team Root", "1")
    with build_runtime(tmp_path / "bundle_engine", studies=frozenset({"ut1"}), volatile_demo=True) as runtime:
        assert runtime.ut1_bundles is not None and runtime.ut1_registries is not None
        runtime.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("ut1", "ranking"), domain="recsys", preset="heavy-gpu-ddp",
            protocol=c.ProtocolSpec(eval_contracts=(d.EvalContract("open", "c", "open", "ndcg"),)),
        ), runtime.owner)

        # REGISTRY_PAGES guard requires canonical page ID
        with pytest.raises(ValueError, match="Canonical registry page ID"):
            reporting.publication_draft(
                namespace=runtime.namespace_id, space="SP", title="Bugs", kind="bugs", page_id="wrong-id",
                expected_parent_id=reporting.REDTEAM_PARENT, base_version="1",
                content=content, artifact=ref, parent_anchor="a", approved_anchor="a",
                validate=lambda _: {"errors": 0},
            )

        deliveries = runtime.supervisor.run_blade(
            runtime.owner, "ut1", "ut1-reporting", "rep-bundle-1",
            {
                "space": "SP", "title": "Cycle 43 Verdict", "kind": "redteam",
                "expected_parent_id": reporting.REDTEAM_PARENT,
                "parent_anchor": "ut1-v3", "approved_anchor": "ut1-v3",
                "content": "<p>Cycle 43 verified findings</p>",
            },
        )
        rep_key = d.ActionKey(deliveries[0].receipt.evidence_ref)
        queued_job = runtime.publications.get(runtime.namespace_id, rep_key)
        runtime.publications.approve(
            ApprovalSelection(rep_key, queued_job.revision, queued_job.draft.digest), runtime.owner,
        )

        def read_cas(aref, _ns):
            with runtime.artifacts.open(aref, None, runtime.owner) as s:
                return s.read()

        publisher = ConfluencePublisher(runtime.publications, remote, read_cas, namespace_id=runtime.namespace_id)
        png_bytes = b"\x89PNG-diagram-bytes"
        attachments = {
            "arch.png": {
                "mime": "image/png", "size": len(png_bytes),
                "sha256": sha256(png_bytes).hexdigest(), "local_validation_ref": "dpi-300-ok",
            },
        }
        mirror_data: list[bytes | None] = [None, None]
        mirror_writes: list[int] = []

        def make_mirror(idx: int):
            def write_m(raw: bytes) -> None:
                mirror_writes.append(idx)
                if idx == 1 and mirror_writes.count(1) == 1:
                    raise OSError("mirror 2 transient outage")
                mirror_data[idx] = raw

            def read_m() -> bytes:
                if mirror_data[idx] is None:
                    raise FileNotFoundError
                return mirror_data[idx]

            return write_m, read_m

        mirrors = (make_mirror(0), make_mirror(1))
        current_md = tmp_path / "current.md"
        current_md.write_text("# Memory\n", encoding="utf-8")
        mem_before = sha256(current_md.read_bytes()).hexdigest()
        reg_bundle = {
            "parent": "", "cycle_id": "c43", "archive_ref": "arch-ok",
            "source_manifest_ref": "src-ok",
            "events": [
                {"registry": "problems", "id": "P-QUERY-CONFLICT", "state": "OPEN", "revision": 1,
                 "scope": "search", "reason": "cos=-0.715", "evidence": ["arch-ok"]},
            ],
        }

        # First pass: Confluence publishes once, mirror 0 writes, mirror 1 fails -> PARTIAL_OBLIGATIONS
        first = runtime.ut1_bundles.settle(
            rep_key, study_id="ut1", publisher=publisher, mirrors=mirrors, mirror_ids=("a", "b"),
            attachments=attachments, read_attachment=lambda _: ("image/png", png_bytes),
            registry_journal=runtime.ut1_registries["ut1"], registry_bundle=reg_bundle,
            verify_ref=lambda r: r in {"arch-ok", "src-ok"},
            memory_path=current_md, memory_block="Cycle 43 active", expected_memory_digest=mem_before,
        )
        assert not first.completed and first.state == "PARTIAL_OBLIGATIONS"
        assert len(remote.writes) == 1
        assert runtime.ut1_registries["ut1"].snapshot()[0] == ""

        with pytest.raises(ProtocolError) as changed:
            runtime.ut1_bundles.settle(rep_key, study_id="ut1", publisher=publisher, mirrors=mirrors,
                                       mirror_ids=("a", "b"))
        assert changed.value.code == ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH
        # Retry: 0 new Confluence writes, 0 new mirror 0 writes, repairs mirror 1, accepts registry & updates memory
        second = runtime.ut1_bundles.settle(
            rep_key, study_id="ut1", publisher=publisher, mirrors=mirrors, mirror_ids=("a", "b"),
            attachments=attachments, read_attachment=lambda _: ("image/png", png_bytes),
            registry_journal=runtime.ut1_registries["ut1"], registry_bundle=reg_bundle,
            verify_ref=lambda r: r in {"arch-ok", "src-ok"},
            memory_path=current_md, memory_block="Cycle 43 active", expected_memory_digest=mem_before,
        )
        assert second.completed and second.state == "COMPLETED"
        assert len(remote.writes) == 1
        assert mirror_writes == [0, 1, 1]
        assert second.registry_head and runtime.ut1_registries["ut1"].snapshot()[0] == second.registry_head
        assert current_md.stat().st_size <= 12_000 and "Cycle 43 active" in current_md.read_text(encoding="utf-8")


def _full_contract(tmp_path):
    groups = {"SHARED": 422, "REC_SHARED": 17, "IC_HEAD": 51, "NB_HEAD": 41, "QUERY_HEAD": 58}
    manifest = {key: [f"{key}-{idx}" for idx in range(n)] for key, n in groups.items()}
    manifest["FROZEN_ALL"] = ["item_bias", "query_bias", "qwen.embed_tokens.weight"]
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    contract = ml.load_param_contract(path, profile_id="4b")
    frozen = contract.expected_frozen_names
    trainable = contract.expected_trainable_names
    evidence = pack._selftest_context()
    evidence.update(frozen_tensor_names=frozen, optimizer_tensors=trainable,
                    frozen_steps=[dict.fromkeys(frozen, "a" * 64) for _ in range(4)],
                    trainable_steps=[dict.fromkeys(trainable, k * 64) for k in "ab"],
                    param_manifest={"expected_frozen_names": frozen, "manifest_sha256": contract.manifest_sha256},
                    packing_invariance={"units_checked": 1536, "new_reach": 0, "isolated_diff": 0})
    return contract, evidence


def test_full_model_contract_and_measured_guards(tmp_path):
    contract, evidence = _full_contract(tmp_path)
    assert contract.expected_trainable_count == 589 and len(contract.expected_frozen_names) == 3
    assert ml.cpu_guards(evidence, param_contract=contract).accepted
    assert not ml.cpu_guards(evidence).accepted
    for field, value in (("manifest_sha256", "0" * 64), ("expected_frozen_names", ["item_bias"])):
        bad = {**evidence, "param_manifest": {**evidence["param_manifest"], field: value}}
        assert not ml.cpu_guards(bad, param_contract=contract).accepted
    for key, value in (("isolated_diff", 5013), ("units_checked", 0), ("new_reach", 1), ("new_reach", False)):
        bad = {**evidence, "packing_invariance": {**evidence["packing_invariance"], key: value}}
        assert not ml.cpu_guards(bad, param_contract=contract).accepted
    evidence.pop("packing_invariance")
    assert not ml.cpu_guards(evidence, param_contract=contract, require_packing_invariance=True).accepted
    evidence["frozen_steps"][2]["item_bias"] = "b" * 64
    assert not ml.cpu_guards(evidence, param_contract=contract).accepted


def test_missing_stage_policy_cannot_fall_back_to_legacy_guards():
    context = {"blade_id": pack.BLADE_GUARD, "stage_policy_digest": "a" * 64}
    envelope = d.TaskEnvelope("gate", "digest", 1, "schema", context)
    obligation = d.Obligation("gate", "ns", "study", "blade_verdict", envelope)
    evidence = {**pack._selftest_context(), "input_digest": "digest"}
    assert ml.cpu_guards(evidence).accepted
    services = pack.Services(lambda _: evidence, None, None, None)
    for policy in ({}, {"minimum_packing_units": 1}):
        verify = pack.guard_verifier(services, policy_for=lambda _, policy=policy: policy)
        result = verify(obligation, {"input_digest": "digest"})
        assert not result.accepted and "policy" in result.reason


def test_capacity_is_measured():
    evidence = {"arrival_mode": "open_loop", "response_length_matched": True, "physical_n_minus_1_tested": True,
                "cold_cache_recovery_ok": True, "canary_duration_hours": 24, "canary_requests": 10000,
                "quantization": "fp8", "semantic_parity_ok": True, "p95_ms": 20}
    assert ml.open_loop_capacity_gate(evidence, max_p95_ms=20).accepted
    for key, value in (("arrival_mode", "closed_loop"), ("physical_n_minus_1_tested", False),
                       ("canary_duration_hours", 23), ("canary_requests", 9999), ("p95_ms", 12346),
                       ("semantic_parity_ok", False), ("cold_cache_recovery_ok", False)):
        result = ml.open_loop_capacity_gate({**evidence, key: value}, max_p95_ms=20)
        assert not result.accepted and not result.payload[key]


def _checkpoint(tmp_path, step):
    from zipfile import ZipFile

    path = tmp_path / f"step{step}_fullstate.pt"
    with ZipFile(path, "w") as archive:
        archive.writestr("run/data.pkl", str(step))
        archive.writestr("run/version", "3")
    return ml.VerifiedCheckpointReceipt(
        step, step // 2, 4, path.stat().st_size, sha256(path.read_bytes()).hexdigest(),
        "config", "plan", str(path), "2026-12-13T10:00:00Z", True, (0, 1, 2, 3),
    )


def test_rotation_keeps_local_copy_until_confirmed_even_at_final(tmp_path):
    local = _checkpoint(tmp_path, 12000)
    earlier = _checkpoint(tmp_path, 8000)
    path, other = Path(local.path), Path(earlier.path)
    pins = ml.ArtifactPinRegistry(tmp_path / "pins.sqlite")
    path.with_suffix(".verified.json").write_bytes(d.canonical_json(local))
    selected = ml.select_latest_verified_checkpoint([other, path], receipts={other: earlier}, min_step=12000)
    assert selected == (path, 12000)
    with pytest.raises(ProtocolError):
        ml.select_latest_verified_checkpoint([other], receipts={other: earlier}, min_step=12000)
    sparse = tmp_path / "empty.pt"
    with sparse.open("wb") as stream:
        stream.truncate(62 * 1024**3)
    with pytest.raises(ValueError):
        ml.inspect_fullstate_zip_metadata(sparse)
    for mirror in (None, earlier, local, replace(local, sha256="f" * 64, path="bad")):
        assert not ml.can_prune_local_checkpoint(local, mirror, is_final=True)[0]
        with pytest.raises(ProtocolError):
            pins.prune_checkpoint(local, mirror, is_final=True)
    pin, = pins.active_pins()
    assert not pins.unpin(pin["pin_id"])
    with pytest.raises(ProtocolError):
        pins.cleanup_target("other", path)
    copy = tmp_path / "durable.pt"
    copy.write_bytes(path.read_bytes().replace(b"12000", b"12001"))
    mirror = replace(local, path=str(copy))
    with pytest.raises(ProtocolError):
        pins.prune_checkpoint(local, mirror, is_final=True)
    with pytest.raises(ProtocolError):
        ml.select_latest_verified_checkpoint([copy], receipts={copy: mirror})
    assert path.exists()
    def publish(receipt):
        assert pins.active_pins(receipt.sha256)
        copy.write_bytes(path.read_bytes())
        return mirror

    with pytest.raises(OSError):
        pins.mirror_checkpoint(local, lambda _: (_ for _ in ()).throw(OSError("offline")))
    assert pins.active_pins(local.sha256)
    with pytest.raises(ProtocolError, match="missing_remote_commit"):
        pins.mirror_checkpoint(local, publish)
    with pytest.raises(ProtocolError, match="missing_remote_commit"):
        pins.prune_checkpoint(local, mirror, is_final=True)
    assert pins.active_pins() and path.exists()
    pins.confirm_storage = lambda row: {
        "backend": "s3", "store_id": "test", "key": "ckpt", "version": "v1",
        "sha256": row.sha256, "size": row.file_size, "committed": True,
    }
    assert pins.mirror_checkpoint(local, publish) == mirror
    assert path.exists() and not pins.active_pins()
    assert pins.prune_checkpoint(local, mirror, is_final=True)
    assert not path.exists() and not pins.active_pins() and copy.exists()


def _restore_parameters(tmp_path):
    checkpoint = _checkpoint(tmp_path, 12000)
    path = Path(checkpoint.path)
    files = {"checkpoint": path}
    state = dict.fromkeys(("model", "optimizer", "scheduler", "scaler", "sampler", "cursor", "accumulation",
                           "exposure", "seed", "schedule", "protocol_digest"), "verified")
    state.update(next_update=12001, global_step=12000, world_size=4, rng_by_rank=dict.fromkeys("0123", "rng"),
                 dry_run_passed=True, files=ml.sha256_manifest(files))
    return {"previous": state, "restored": state.copy(), "checkpoint_files": files, "previous_terminal": True,
            "checkpoint_path": path}


def test_hybrid_passport_and_restore_binding(tmp_path):
    params = _restore_parameters(tmp_path)
    stages = ml.stage_plan({"fit": ["train"], "predict": ["score"]}, profile="full_4b_4gpu")
    assert [s.timeout_s for s in stages] == [216000, 7200]
    assert stages[0].resources.reserve_node and stages[0].resources.gang == 4
    with pytest.raises(ValueError, match="world size"):
        ml.resume_plan(ml.stage_plan({"fit": ["train"], "predict": ["score"]}), resume_argv=("train",), **params)
    argv = ("train", "--ignore-config-fingerprint")
    with pytest.raises(ValueError, match="passport"):
        ml.resume_plan(stages, resume_argv=argv, **params)
    audit = {"overlap_count": 0, "client_ids_checked": True, "personal_cutoffs_checked": True}
    passport = ml.HybridContinuationPassport(12000, dict.fromkeys("0123", 3000), {"remaining": 34422},
                                             dict.fromkeys(("NEW19", "MB3X", "OOT"), audit))
    with pytest.raises(ValueError, match="audit"):
        ml.validate_hybrid_continuation(replace(passport, holdout_overlap_audit={}))
    fit, predict = ml.resume_plan(stages, resume_argv=argv, passport=passport, **params)
    assert fit.argv == (*argv, "--resume-fullstate", str(params["checkpoint_path"]))
    assert fit.checkpoint["next_update"] == 12001 and set(predict.inputs) == set(fit.outputs)
    params["restored"]["global_step"] = 8000
    with pytest.raises(ValueError, match="verified"):
        ml.resume_plan(stages, resume_argv=argv, passport=passport, **params)


def test_full_profile_cpu_fit_after_bundle_restore_and_idempotent_resume(tmp_path):
    import sys
    from time import sleep

    from looplab.adapters.authority.sqlite_store import VaultReadback, ExecutionReadback
    from looplab.adapters.authority.state_backup import backup_state_bundle, restore_state_bundle
    from looplab.packs.samokat_ut1.composition import build_runtime

    contract, evidence = _full_contract(tmp_path)
    workspace = tmp_path / "src"
    workspace.mkdir()
    fit_log = tmp_path / "calls"
    (workspace / "train.py").write_text(
        "import os, sys, pathlib\n"
        "assert os.environ['CUDA_VISIBLE_DEVICES'] == '' and os.environ['UT1_PACKED_BACKBONE'] == '1'\n"
        "assert sys.argv[1] == '--resume-fullstate' and pathlib.Path(sys.argv[2]).exists()\n"
        f"pathlib.Path({str(fit_log)!r}).open('a').write('fit')\n"
        "import json, hashlib\n"
        "weights = pathlib.Path('weights.pt').resolve()\n"
        "weights.write_bytes(b'weights')\n"
        "digest = hashlib.sha256(weights.read_bytes()).hexdigest()\n"
        "row = dict(attempt_id=os.environ['LOOPLAB_ATTEMPT_ID'], global_step=46422, world_size=4, "
        "config_fingerprint=os.environ['LOOPLAB_CONFIG_DIGEST'], plan_contract_fp='plan', available=True, "
        f"weights_sha256=digest, sha256=digest, manifest_sha256={contract.manifest_sha256!r}, "
        "path=str(weights), weights_uri=str(weights))\n"
        f"for name in {list(ml.RECEIPT_OUTPUTS.values())!r}: pathlib.Path(name).write_text(json.dumps(row))\n"
    )
    fit = (sys.executable, "train.py")
    resume = {**_restore_parameters(tmp_path), "resume_argv": fit}
    commands = {"fit": fit, "predict": ("sh", "-c", 'test -n "$LOOPLAB_STAGE_INPUTS" && echo row > predictions')}
    kwargs = {"studies": frozenset({"ut1"}), "volatile_demo": True, "inventory_provider": ml.simulated_h200_inventory()}
    with build_runtime(tmp_path / "state", **kwargs) as rt:
        assert rt.ut1_review_worker.runtime is rt and rt.ut1_ml._require_runtime() is rt
        receipt = rt.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("ut1", "task"), domain="domain", preset="heavy-gpu-ddp",
            protocol=ml.default_ut1_protocol_spec(closure_sha256="b" * 64),
        ), rt.owner)
        assert receipt.error is None
        marker = tmp_path / "checkpoint-ready"

        def prefix(key):
            return rt.ut1_ml.submit_experiment(
                "ut1", experiment_id="prefix", attempt_id="prefix", arm_name="prefix", workspace=workspace,
                commands={**commands, "fit": (sys.executable, "-c",
                          f"from pathlib import Path; import time; Path({str(marker)!r}).touch(); time.sleep(20)")},
                profile="full_4b_4gpu", param_contract=contract, require_packing_invariance=True, idempotency_key=key,
            )

        assert prefix("prefix-hold").error.code == ErrorCode.ADMISSION_REFUSED
        assert rt.ut1_ml.satisfy_cpu_gates(
            "ut1", evidence_builder=lambda ob: _bound_evidence(ob, evidence), builtin_inputs=_builtin_inputs,
        )
        assert not prefix("prefix-admit").error
        deadline = monotonic() + 10
        while monotonic() < deadline:
            assert not rt.tick().errors
            state = rt.service.status(c.StatusCommand("ut1", "full"), rt.owner)
            active = next(stage for stage in state.stages if stage.role == "fit")
            if marker.exists() and active.state == d.StageState.RUNNING:
                break
            sleep(.03)
        assert active.state == d.StageState.RUNNING
        lookup = rt.supervisor._lookup(active)
        try:
            snapshot = backup_state_bundle(rt.state_dir, tmp_path / "archive", volatile_demo=True)
        finally:
            rt.compute.cancel(lookup.native_ref, lookup.fence)
        stopped = rt.compute.reconcile(lookup)
        assert stopped.release_proof and stopped.elapsed_s > 0
    db = restore_state_bundle(snapshot, tmp_path / "fresh", volatile_demo=True)
    incarnation = db.health().store_incarnation_id
    db.reconcile_restore(incarnation, lambda *_: VaultReadback(incarnation, {}, "vault-readback"),
                         lambda *_: ExecutionReadback(
                             incarnation, "empty-native-inventory", release_proofs=(stopped.release_proof,),
                             device_hours_by_invocation={active.invocation_key: stopped.elapsed_s * 4 / 3600},
                         ))
    with build_runtime(tmp_path / "fresh", **kwargs) as rt:
        def submit(key):
            return rt.ut1_ml.submit_experiment(
                "ut1", experiment_id="exp", attempt_id="att", arm_name="resume", workspace=workspace,
                commands=commands, profile="full_4b_4gpu", param_contract=contract, require_packing_invariance=True,
                fit_env={"UT1_PACKED_BACKBONE": "1"}, idempotency_key=key, resume=resume,
            )

        assert submit("hold").error.code == ErrorCode.ADMISSION_REFUSED
        assert rt.ut1_ml.satisfy_cpu_gates(
            "ut1", evidence_builder=lambda ob: _bound_evidence(ob, evidence), builtin_inputs=_builtin_inputs,
        )
        admitted = submit("resume")
        assert not admitted.error and submit("resume") == admitted
        deadline = monotonic() + 15
        while monotonic() < deadline:
            report = rt.tick()
            assert not report.errors
            full = rt.service.status(c.StatusCommand("ut1", "full"), rt.owner)
            if any(row.state == d.AttemptState.SUCCEEDED for row in full.attempts):
                break
            sleep(.03)
        attempts = {row.attempt_id: row for row in full.attempts}
        assert attempts["prefix"].state == d.AttemptState.CRASHED
        assert attempts["prefix"].device_hours_spent == stopped.elapsed_s * 4 / 3600
        assert attempts["att"].state == d.AttemptState.SUCCEEDED
        assert len(attempts) == 2 and len(full.stages) == 4 and fit_log.read_text() == "fit"
        assert attempts["att"].device_hours_spent > 0


def test_factory_open_evaluators_and_explicit_backup(tmp_path, monkeypatch):
    from looplab.packs.samokat_ut1.composition import from_env

    for name in ("LOOPLAB_UT1_VAULT_KEY_HEX", "LOOPLAB_AGENT_REGISTRY", "LOOPLAB_UT1_ALPHA_FAMILY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOOPLAB_BACKUP_DIR", str(tmp_path / "archives"))
    monkeypatch.setenv("LOOPLAB_VOLATILE_DEMO", "1")
    monkeypatch.setenv("LOOPLAB_UT1_OPEN_EVAL_SH", "true")
    variable = "LOOPLAB_UT1_OPEN_EVALUATORS_JSON"
    monkeypatch.setenv(variable, '{"contract:":["invalid"]}')
    with pytest.raises(ValueError, match="contract"):
        from_env()
    monkeypatch.setenv(variable, '{"contract:extra":["extra","--flag"]}')
    with from_env() as runtime:
        assert runtime.supervisor._stage_files.open_evaluators == {
            "contract:open": ("sh", "-c", "true"), "contract:extra": ("extra", "--flag"),
        }
        archive = runtime.backup_journals()
        assert archive.parent == tmp_path / "archives" and archive.is_file()


def test_nested_trainer_manifest_schema_and_path_alias_guards(tmp_path):
    import os

    groups = {"SHARED": 422, "REC_SHARED": 17, "IC_HEAD": 51, "NB_HEAD": 41, "QUERY_HEAD": 58}
    inner = {key: [f"{key}.{idx}" for idx in range(count)] for key, count in groups.items()}
    inner["FROZEN_ALL"] = ["item_bias", "query_bias", "qwen.embed_tokens.weight"]
    nested_path = tmp_path / "trainable_param_manifest.json"
    nested_path.write_text(json.dumps({
        "arch": "unified_qwen05b_ut1_v12", "serves_tasks": ["IC", "NB", "QUERY"],
        "plan_meta": {"packer_version": "v4"}, "param_groups": [], "manifest": inner,
    }))
    contract = ml.load_param_contract(nested_path, profile_id="ut1_v40_4b_full")
    assert contract.expected_frozen_names == ("item_bias", "query_bias", "qwen.embed_tokens.weight")
    assert contract.expected_trainable_count == 589

    bad_path = tmp_path / "ambiguous.json"
    bad_path.write_text(json.dumps({"FROZEN_ALL": ["item_bias"], "manifest": inner}))
    with pytest.raises(ValueError, match="nested"):
        ml.load_param_contract(bad_path)

    missing_path = tmp_path / "missing.json"
    missing_path.write_text(json.dumps({"manifest": {k: v for k, v in inner.items() if k != "QUERY_HEAD"}}))
    with pytest.raises(ValueError, match="QUERY_HEAD"):
        ml.load_param_contract(missing_path)

    envelope = d.TaskEnvelope("gate", "digest", 1, "schema", {
        "blade_id": pack.BLADE_GUARD, "expected_manifest_sha256": contract.manifest_sha256,
        "param_contract": contract,
    })
    obligation = d.Obligation("gate", "ns", "study", "blade_verdict", envelope)
    bad_evidence = {**pack._selftest_context(), "input_digest": "digest", "param_manifest": None}
    verify = pack.guard_verifier(pack.Services(lambda _: bad_evidence, None, None, None))
    denied = verify(obligation, {"input_digest": "digest"})
    assert not denied.accepted and "manifest" in denied.reason.lower()

    sub = tmp_path / "run"
    sub.mkdir()
    local = _checkpoint(sub, 12000)
    dotdot = replace(local, path=str(sub / ".." / "run" / Path(local.path).name))
    assert not ml.can_prune_local_checkpoint(local, dotdot, is_final=True)[0]
    link_dir = tmp_path / "alias"
    link_dir.symlink_to(sub, target_is_directory=True)
    via_dir_link = replace(local, path=str(link_dir / Path(local.path).name))
    assert not ml.can_prune_local_checkpoint(local, via_dir_link, is_final=True)[0]
    hardlink = tmp_path / "hardlinked_fullstate.pt"
    os.link(local.path, hardlink)
    assert not ml.can_prune_local_checkpoint(local, replace(local, path=str(hardlink)), is_final=True)[0]


def test_cpu_receipt_immutable_bound_and_no_boolean_acceptance(tmp_path):
    from looplab.packs.samokat_ut1.composition import _default_builtin_gate

    digest = "d" * 64
    env = d.TaskEnvelope("gate", digest, 1, "schema", {"blade_id": "temporal-leakage"})
    ob = d.Obligation("gate", "ns", "study", "blade_verdict", env)
    assert not _default_builtin_gate(ob, {"input_digest": digest, "builtin_gate_verified": True}).accepted
    runner = ml.UT1MLRunner(tmp_path, ml.ArtifactPinRegistry(tmp_path / "pins"))
    data = {**pack._selftest_context(), "input_digest": digest, "source_digest": "a" * 64}
    with pytest.raises(ValueError):
        runner.record_cpu_evidence("b" * 64, data)
    assert runner.record_cpu_evidence(digest, data) == runner.record_cpu_evidence(digest, data)
    with pytest.raises(ProtocolError) as changed:
        runner.record_cpu_evidence(digest, {**data, "source_digest": "b" * 64})
    assert changed.value.code == ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH
    binding = {"blade_id": pack.BLADE_GUARD, "source_digest": "b" * 64, "source_ref": {"sha256": "b" * 64}}
    guard = pack.guard_verifier(pack.Services(runner.read_cpu_evidence, None, None, None))
    denied = guard(replace(ob, envelope=replace(env, context=binding)), {"input_digest": digest})
    assert not denied.accepted and "source" in denied.reason


def test_preflight_contract_and_verified_handoff():
    data = pack._selftest_context()
    assert ml.cpu_guards(data).payload["train_eval_contract_parity"]
    for field in data["eval_contract"]:
        bad = {**data, "eval_contract": {**data["eval_contract"], field: "different"}}
        assert not ml.cpu_guards(bad).accepted
    ckpt = {"global_step": 12000, "sha256": "f" * 64, "config_fingerprint": "cfg"}
    handoff = {"attempt_id": "a", "checkpoint_sha256": ckpt["sha256"], "last_step": 12000,
               "config_fingerprint": "cfg", "fact_refs": ["observed"], "agent_note": "continue"}
    args = {"attempt_id": "a", "checkpoint": ckpt, "verified_facts": ["observed"]}
    assert ml.continuation_state(handoff, **args)["next_update"] == 12001
    for key, wrong in (("attempt_id", "b"), ("last_step", 12001), ("checkpoint_sha256", "e" * 64),
                       ("config_fingerprint", "other"), ("fact_refs", ["invented"])):
        with pytest.raises(ValueError):
            ml.continuation_state({**handoff, key: wrong}, **args)


def test_checkpoint_access_time_and_contract_filter(tmp_path):
    import os

    older = _checkpoint(tmp_path, 24000)
    latest = _checkpoint(tmp_path, 28000)
    os.utime(latest.path, ns=(1, Path(latest.path).stat().st_mtime_ns))
    receipts = {Path(c.path): c for c in (latest, older)}
    assert ml.select_latest_verified_checkpoint(tuple(receipts), receipts=receipts)[1] == 28000
    for field, wrong in (("config_fingerprint", "other"), ("plan_contract_fp", "other"), ("world_size", 2)):
        with pytest.raises(ProtocolError):
            ml.select_latest_verified_checkpoint(tuple(receipts), receipts=receipts, **{field: wrong})
    receipts[Path(latest.path)] = replace(latest, config_fingerprint="other")
    with pytest.raises(ProtocolError, match="Ambiguous"):
        ml.select_latest_verified_checkpoint(tuple(receipts), receipts=receipts)
    assert ml.select_latest_verified_checkpoint(
        tuple(receipts), receipts=receipts, config_fingerprint="config", plan_contract_fp="plan", world_size=4,
    )[1] == 24000


@pytest.mark.parametrize("profile", ["full_05b_2gpu", "full_4b_4gpu"])
def test_full_profiles_reject_empty_receipts(tmp_path, profile):
    from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore
    from looplab.runtime.managed_stage import ManagedStageFiles
    from functools import partial

    fit, predict = ml.stage_plan({"fit": ["train"], "predict": ["score"]}, profile=profile)
    assert fit.outputs == ml.RECEIPT_OUTPUTS and set(predict.inputs) == set(fit.outputs)
    files = ManagedStageFiles(tmp_path, LocalCASArtifactStore(tmp_path / "store"))
    files.validate_outputs = partial(ml.validate_fit_outputs, runtime=None, runner=None)
    stage = d.StageRun("a", "fit", 1, "fit", "inv", spec=fit)
    work = tmp_path / "inv" / "work"
    work.mkdir(parents=True)
    for name in fit.outputs.values():
        (work / name).write_text("{}")
    result, refs = files.settle(stage, d.ExecutionObservation(
        "inv", d.ExecutionFence("inc", 1), d.StageState.SUCCEEDED, exit_code=0,
    ), d.AccessContext("owner", "ns", "s", "owner"))
    assert not refs and result.state == d.StageState.FAILED


@pytest.mark.parametrize("after_commit", [False, True])
def test_vault_replays_statistical_write_without_second_label_read(tmp_path, monkeypatch, after_commit):
    from looplab.packs.trust.alpha_spending import AlphaSpendingLedger

    actor = d.AccessContext("owner", "ns", "session", "owner")
    signer = ProtectedSigner(b"x" * 32)
    ledger = AlphaSpendingLedger(tmp_path / "alpha", "family")
    ledger.register_release(d.DatasetRelease("dev", "1" * 64, "dev"), "development", ["a"])
    ledger.register_release(d.DatasetRelease("lock", "2" * 64, "lock"), "lockbox", ["b"])
    opts = {"registered": lambda _: True, "authorize": lambda *_: True, "alpha_ledger": ledger}
    vault = ProtectedVault(tmp_path / "vault", signer, create=True, **opts)
    digest = sha256(b"pred").hexdigest()
    binding = d.ProtectedBinding("ns", "study", 1, "inc", "a", "c" * 64, "2" * 64, "e" * 64,
                                 "slot", "ticket", d.InferentialTier.FINAL_LOCKBOX, digest)
    admission = vault.admit(actor, binding, prediction_digest=digest, allowed_slots=("slot",))
    reads = []

    def score(*_):
        reads.append(True)
        return b'{"score":0.8,"p_value":0.01}'

    with pytest.raises(ProtocolError):
        vault.score(actor, admission, b"wrong", score)
    assert not reads and not ledger.published_budget().lockbox_spent
    finish = ledger.finish_lockbox_burn

    def interrupt(result):
        if after_commit:
            finish(result)
        raise OSError("journal unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "finish_lockbox_burn", interrupt)
        with pytest.raises(OSError):
            vault.score(actor, admission, b"pred", score)
    reopened = ProtectedVault(tmp_path / "vault", signer, **opts)
    reopened.score(actor, admission, b"pred", score)
    assert ledger.lockbox_view().slots[0].score == .8 and len(reads) == 1
    with pytest.raises(ProtocolError):
        reopened.score(actor, admission, b"pred", score)
    assert len(reads) == 1


@pytest.mark.parametrize("after_commit", [False, True])
def test_vault_replays_confirmatory_wave_write_without_second_label_read(tmp_path, monkeypatch, after_commit):
    from looplab.packs.trust.alpha_spending import AlphaSpendingLedger

    actor = d.AccessContext("owner", "ns", "session", "owner")
    signer = ProtectedSigner(b"y" * 32)
    ledger = AlphaSpendingLedger(tmp_path / "alpha_wave", "family")
    ledger.register_release(d.DatasetRelease("dev", "1" * 64, "dev"), "development", ["d1"])
    ledger.register_release(d.DatasetRelease("conf", "3" * 64, "conf"), "confirmatory", ["u1", "u2"])
    ledger.open_wave("w1", "conf", ["arm1", "arm2"], ["u1", "u2"])
    opts = {"registered": lambda _: True, "authorize": lambda *_: True, "alpha_ledger": ledger}
    vault = ProtectedVault(tmp_path / "vault_wave", signer, create=True, **opts)
    digest1 = sha256(b"pred1").hexdigest()
    digest2 = sha256(b"pred2").hexdigest()
    b1 = d.ProtectedBinding("ns", "study", 1, "inc", "a1", "c" * 64, "3" * 64, "e" * 64,
                            "arm1", "t1", d.InferentialTier.CONFIRMATORY_WAVE, digest1)
    b2 = d.ProtectedBinding("ns", "study", 1, "inc", "a2", "c" * 64, "3" * 64, "e" * 64,
                            "arm2", "t2", d.InferentialTier.CONFIRMATORY_WAVE, digest2)
    adm1 = vault.admit(actor, b1, prediction_digest=digest1, allowed_slots=("arm1", "arm2"), wave_id="w1")
    adm2 = vault.admit(actor, b2, prediction_digest=digest2, allowed_slots=("arm1", "arm2"), wave_id="w1")
    reads = []

    def score(_binding, raw):
        reads.append(raw)
        return b'{"score":0.75,"p_value":0.005}'

    vault.score(actor, adm1, b"pred1", score)
    settle = ledger.settle_slot

    def interrupt(wave_id, arm_id, result):
        if after_commit:
            settle(wave_id, arm_id, result)
        raise OSError("wave journal interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "settle_slot", interrupt)
        with pytest.raises(OSError):
            vault.score(actor, adm2, b"pred2", score)
    assert reads == [b"pred1", b"pred2"]
    reopened = ProtectedVault(tmp_path / "vault_wave", signer, **opts)
    reopened.score(actor, adm2, b"pred2", score)
    assert reads == [b"pred1", b"pred2"] and ledger.wave_view("w1").state == "RELEASED"


def test_pack_upgrade_keeps_frozen_registrations_until_amend(tmp_path, monkeypatch):
    from looplab.packs.samokat_ut1.composition import build_runtime

    parse = pack.parse_manifest

    def legacy(raw, *, code_digest):
        doc = json.loads(raw)
        doc["version"] = "2.0.2"
        return parse(d.canonical_json(doc), code_digest=d.content_digest(("legacy", code_digest)))

    options = {"studies": frozenset({"ml"}), "volatile_demo": True}
    with monkeypatch.context() as patch:
        patch.setattr(pack, "parse_manifest", legacy)
        with build_runtime(tmp_path, **options) as lab:
            result = lab.service.start(c.StartCommand(
                create_spec=c.CreateStudySpec("ml", "training"), domain="domain", preset="heavy-gpu-ddp",
            ), lab.owner)
            assert result.error is None, result.error
            query = d.AuthorityQuery(lab.namespace_id, "ml")
            old = lab.authority.snapshot(query, lab.owner).revisions[0]
    with build_runtime(tmp_path, **options) as lab:
        assert lab.authority.snapshot(query, lab.owner).revisions == (old,)
        result = lab.service.submit(c.SubmitAmend(
            "ml", c.AmendPayload("upgrade", preset="heavy-gpu-ddp"), protocol_rev=old.protocol_rev,
        ), lab.owner)
        assert result.error is None, result.error
        previous, current = lab.authority.snapshot(query, lab.owner).revisions
        assert previous == old
        for rev, version in ((old, "2.0.2"), (current, pack.PACK_VERSION)):
            rows = [r for r in rev.blade_manifests if r.blade_id.startswith("ut1-")]
            assert len(rows) == 4
            for row in rows:
                assert row.version == version
                selection = d.BladeSelection(row.blade_id, version)
                assert lab.blades.resolve(selection).manifest_digest == row.manifest_digest


def test_preflight_actual_files_and_ut1_launch(tmp_path):
    from looplab.runtime.managed_stage import capture_source_with_git
    from .test_flex_plan import amend, flex_runtime, submit, wait_for
    from .test_v21_upgrade import git

    work = tmp_path / "model"
    work.mkdir()
    git(work, "init")
    (work / "model.py").write_text("print(1)")
    git(work, "add", ".")
    git(work, "-c", "user.name=Tester", "-c", "user.email=t@example.org", "commit", "-m", "fast")
    with flex_runtime(tmp_path) as lab:
        source, info = capture_source_with_git(work, lab.artifacts, lab.owner, excluded=set())
        for name, value in (("bad", "2"), ("good", "1")):
            stage = d.StageSpec("check", "preflight", ("sh", "-c", f"echo 1 > old; echo {value} > new"),
                                outputs={"reference": "old", "candidate": "new"})
            assert not submit(lab, name, stage=stage, source=source, git_info=info).error
        wait_for(lab, good="SUCCEEDED", bad="SUCCEEDED")
        assert amend(lab, 1, runtime_gate="bad").error
        assert not amend(lab, 1, runtime_gate="good", strategy={"anchor_attempt_id": "good"}).error
        assert submit(lab, "wrong-code").error
        assert submit(lab, "dirty", source=source, git_info={**info, "git_dirty": True}).error
        assert submit(lab, "wrong-git", source=source, git_info={**info, "git_head_sha": "0"*40}).error
        runner = ml.UT1MLRunner(tmp_path / "pack", ml.ArtifactPinRegistry(tmp_path / "pins.sqlite"))
        runner.attach(lab)
        args = {"experiment_id": "next", "attempt_id": "next", "arm_name": "next", "workspace": work,
                "commands": {"fit": ["train", "--cat-id-dropout=0.1"], "predict": ["predict"]},
                "parent_attempt_ids": ("good",), "gpu_indices": (2, 3), "fit_overrides": {"--cat-id-dropout": 0.0},
                "predict_overrides": {"--lc_full_contract": 1}}
        assert runner.submit_experiment("ml", eval_contract_id="missing", **args).error
        receipt = runner.submit_experiment("ml", eval_contract_id="live", **args)
        assert not receipt.error, receipt.error
        row = receipt.response["attempt"]
        assert row.runtime_gate["attempt_id"] == "good" and row.runtime_gate["status"] == "EXACT_MATCH"
        assert row.git_provenance["git_head_sha"] == git(work, "rev-parse", "HEAD")
        assert row.launch_overrides == {"fit": {"--cat-id-dropout": "0.0"}, "predict": {"--lc_full_contract": "1"}}
        events = lab.authority.events(None, 100, lab.owner).items
        event = [x for x in events if x.event_type == "attempt.snapshot_frozen"][-1]
        assert event.payload["attempt"] == row and event.payload["eval_contract_id"] == "live"
        assert amend(lab, 2, runtime_gate=None).error

        # Sequential runtime optimization detour (good -> good2) without dropping runtime_gate first.
        from unittest.mock import Mock

        out = StringIO()
        client = Mock()
        client.status.return_value = d.to_wire(lab.service.status(c.StatusCommand("ml", "full"), lab.owner))
        assert cli.main(["lineage", "--study", "ml"], client=client, stdout=out) == 0
        assert "--cat-id-dropout" in out.getvalue() and "--lc_full_contract" in out.getvalue()

        assert not amend(lab, 2, attempts={"next": {"action": "park"}}).error
        (work / "model.py").write_text("print(1 + 0)")
        git(work, "add", ".")
        git(work, "-c", "user.name=Tester", "-c", "user.email=t@example.org", "commit", "-m", "faster-v2")
        source2, info2 = capture_source_with_git(work, lab.artifacts, lab.owner, excluded=set())
        stage2 = d.StageSpec("check", "preflight", ("sh", "-c", "echo 1 > old; echo 1 > new"),
                             outputs={"reference": "old", "candidate": "new"})
        assert not submit(lab, "good2", stage=stage2, source=source2, git_info=info2).error
        wait_for(lab, good2="SUCCEEDED", next="READY")
        assert not amend(
            lab, 3, runtime_gate="good2", attempts={"next": {"action": "supersede"}},
        ).error
        receipt2 = runner.submit_experiment(
            "ml", eval_contract_id="live",
            **{**args, "experiment_id": "next2", "attempt_id": "next2", "parent_attempt_ids": ("good2",)},
        )
        assert not receipt2.error, receipt2.error
        assert receipt2.response["attempt"].runtime_gate["attempt_id"] == "good2"


def test_override_validation_and_config_identity():
    commands = {"fit": ("train", "--cat-id-dropout", "0.1"), "predict": ("predict",)}
    base = ml.stage_plan(commands)
    changed = ml.stage_plan(commands, fit_overrides={"--cat-id-dropout": 0.0, "--live-cart-lambda": 0.025})
    assert changed[0].argv == ("train", "--cat-id-dropout", "0.0", "--live-cart-lambda", "0.025")
    assert base[0].argv == commands["fit"] and base[1] == changed[1]
    assert d.content_digest(base) != d.content_digest(changed)
    for flags in ({"--bad flag": 1}, {"--foo": float("nan")}, {"--foo": True},
                  {"--foo": "--next"}, {"--resume-fullstate": "file"}):
        with pytest.raises(ValueError):
            ml.stage_plan(commands, fit_overrides=flags)
    with pytest.raises(ValueError, match="inline shell"):
        ml.stage_plan({"fit": ("bash", "-lc", "python train.py"), "predict": ("predict",)},
                      fit_overrides={"--cat-id-dropout": 0.0})
    with pytest.raises(ValueError, match="conflicts"):
        ml.stage_plan({"fit": ("train", "--cat_id_dropout", "0.1"), "predict": ("predict",)},
                      fit_overrides={"--cat-id-dropout": 0.0})
    with pytest.raises(ValueError, match="Duplicate"):
        ml.stage_plan({**commands, "fit": ("train", "--x=1", "--x=2")}, fit_overrides={"--x": 1})
    for indices in ((1, 1), (0,), (-1, 2), (True, 1)):
        with pytest.raises(ValueError):
            replace(ml.h200(2), gpu_indices=indices)


def evidence(envelope, param_sha):
    ctx = envelope["context"]
    if ctx["blade_id"] == "ut1-cpu-guards":
        names = ["item_bias", "query_bias", "qwen.embed_tokens.weight"]
        return {**pack._selftest_context(), "input_digest": envelope["input_digest"],
                "param_manifest": {"manifest_sha256": param_sha}, "frozen_tensor_names": names,
                "frozen_steps": [dict.fromkeys(names, "a"*64)] * 4,
                "source_digest": ctx["source_digest"]}
    return _builtin_inputs(SimpleNamespace(envelope=SimpleNamespace(**envelope)))


def check(test, detail="Failed pilot acceptance"):
    if not test:
        pytest.fail(str(detail))


def wait(lab, ready):
    deadline = monotonic() + 60
    while monotonic() < deadline:
        tick = lab.tick()
        check(not tick.errors, tick.errors)
        if ready():
            return
        sleep(.025)
    pytest.fail(str([(s.stage_id, s.state, s.exit_code) for s in snapshot(lab).stages]))


def test_wave33_native(tmp_path, monkeypatch):
    import subprocess

    data = recipe(tmp_path)
    state = tmp_path / "engine"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state))
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    common = data["common"]
    arm_a, arm_b = [a["arm"] for a in data["arms"]]
    preds = tmp_path / "scores/preds"
    anchor = manifest({**common, "predictions": str(preds)}, common["anchor"], False)
    batch = tmp_path / "anchor.json"
    batch.write_text(json.dumps(anchor))
    subprocess.run([common["torchrun"], "--manifest-json", str(batch), "--ckpt-path", common["anchor_path"]],
                   check=True)
    with build_runtime(state, studies=frozenset({"ml"}), volatile_demo=True,
                       inventory_provider=ml.simulated_h200_inventory()) as lab:
        client = LoopLabClient(lab.service, lab.owner)
        check(not lab.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec("ml", "training"), domain="domain", preset="heavy-gpu-ddp",
            protocol=c.ProtocolSpec(eval_contracts=(d.EvalContract("open", "c1", "val_explore", "rec"),),
                                    device_hours_cap=120)), lab.owner).error)
        blocked = submit(lab, "bad", stage=d.StageSpec("predict", "predict", ("read", "/eval_NEw_19/data")))
        check(blocked.error and blocked.error.guard_id == "protected_release")
        check(not submit(lab, "old33", stage=d.StageSpec("post", "post", ("false",))).error)
        check(not amend(lab, 1, attempts={"old33": {"action": "park"}}).error)
        source, info = capture_source_with_git(Path(data["arms"][0]["workspace"]), lab.artifacts, lab.owner,
                                               excluded=set())
        speed = d.StageSpec("speed", "preflight", ("sh", "-c", "echo 42 > ref && echo 42 > fast"),
                            outputs={"reference": "ref", "candidate": "fast"})
        receipt = submit(lab, "speedup", stage=speed, source=source, git_info=info)
        check(not receipt.error, receipt.error)
        wait(lab, lambda: any(a.attempt_id == "speedup" and a.state == "SUCCEEDED" for a in snapshot(lab).attempts))
        check(not amend(lab, 2, runtime_gate="speedup", attempts={"old33": {"action": "supersede"}}).error)
        for arm in data["arms"]:
            arm["parents"] = ["speedup"]
        # Expensive >30 dev-h profile still blocks fail-closed without CPU evidence:
        full_data = {
            **data,
            "common": {**common, "profile": "full_05b_2gpu"},
            "arms": [{**a, "arm": a["arm"] + "_full", "run": a["run"] + "_full"} for a in data["arms"]],
        }
        check(set(submit_pair(full_data, client=client)["held"]) == {arm_a + "_full", arm_b + "_full"})
        # Cheap <=30 dev-h exploratory pilot admits without blocking on CPU preflight:
        result = submit_pair(data, client=client, parked=True)
        check(result["parked"] == [arm_a, arm_b])
        check(not pair_status(data, client=client)["complete"])
        check(not lab.tick().errors and not (tmp_path / arm_a).exists())
        check(submit_pair(data, client=client)["released"] == [arm_a, arm_b])
        try:
            wait(lab, lambda: all((tmp_path / tag / "started").exists() for tag in (arm_a, arm_b)))
            a, b = [json.loads((tmp_path / tag / "started").read_text()) for tag in (arm_a, arm_b)]
            check({a[0], b[0]} == {"0,1", "2,3"} and a[1] != b[1] and (a[2], b[2]) == ("a", "b"))
            check(a[3][a[3].index("--cat-id-dropout") + 1] == "0.0")
            check(b[3].count("--live-cart-lambda") == 1 and "0.02505165" in b[3])
        finally:
            (tmp_path / "release").touch()
        wait(lab, lambda: all(a.state in {"SUCCEEDED", "FAILED", "SUPERSEDED"} for a in snapshot(lab).attempts))
        snap = snapshot(lab)
        for tag in (arm_a, arm_b):
            rows = {s.stage_id: s for s in snap.stages if s.attempt_id == tag}
            check(all(s.state == "SUCCEEDED" and s.exit_code == 0 for s in rows.values()),
                  [(s.stage_id, s.state, s.exit_code) for s in rows.values()])
            attempt = next(a for a in snap.attempts if a.attempt_id == tag)
            check(attempt.runtime_gate["attempt_id"] == "speedup" and attempt.estimated_device_hours > 12)
            check(rows["sla"].spec.resources.accelerator_count == 1)
            check(not list((tmp_path / tag).glob("*step8000_fullstate.pt")))
            check((tmp_path / tag / "other_final_fullstate.pt").exists())
            with lab.artifacts.open(d.ArtifactRef(rows["bootstrap"].output_manifest_ref), None, lab.owner) as src:
                entry = json.load(src)["outputs"]["verdict"]["entries"][0]
            with lab.artifacts.open(d.ArtifactRef(entry["sha256"]), None, lab.owner) as src:
                result = json.load(src)
            check(len(result["rec"]) == 6 and len(result["query"]) == 4)
            check(len(result["live_cart"]) == (8 if tag == arm_a else 2))
            check(result["decision"] == "REVIEW")
        check(pair_status(data, client=client)["complete"])


def test_pilot_open8_constraints_and_overrides(tmp_path):
    data = recipe(tmp_path)
    a, b = data["arms"]
    common = {**data["common"], "predictions": str(tmp_path)}
    jobs = manifest(common, a["arm"], True)["jobs"]
    check([job["task"] for job in jobs] == ["rec"] * 2 + ["query"] * 4 + ["live_cart"] * 2)
    check(all(job["strict_strip_lag1h"] and job["l_cap"] == 1024 for job in jobs[:6]))
    check(all(job["top_k"] == 400 and job["eval_view"] == "all" for job in jobs[:2]))
    check(all(job["live_cart_full_ic_contract"] and job["top_k"] == 200 for job in jobs[-2:]))
    with pytest.raises(ValueError, match="Protected"):
        manifest({**common, "cart": "/eval_new-19/x"}, a["arm"], False)
    with pytest.raises(ValueError, match="Colliding"):
        plan_pair({**data, "arms": [a, {**b, "soa": a["soa"]}]})
    for key in ("MASTER_PORT", "PET_MASTER_PORT", "CUDA_VISIBLE_DEVICES"):
        with pytest.raises(ValueError):
            plan_pair({**data, "arms": [a, {**b, "env": {key: "1"}}]})
    with pytest.raises(ValueError):
        plan_pair({**data, "arms": [a, {**b, "switches": ["--live-cart-lambda"]}]})


def test_pilot_receipt_before_discard(tmp_path):
    pins = ml.ArtifactPinRegistry(tmp_path / "pins.sqlite")
    local, durable = tmp_path / "local", tmp_path / "durable"
    local.mkdir()
    durable.mkdir()
    cfg = {"output": str(local), "durable": str(durable), "steps": 11494, "plan_fp": "fp", "run": "run",
           "arm": "a", "pins": str(pins.path), "discard": True}
    weight = local / "run_ema_fp32.pt"
    weight.write_bytes(b"weights")
    remote = durable / weight.name
    remote.write_bytes(b"damaged")
    receipt = d.canonical_json({"status": "RUN_FIT_COMPLETE", "ema_ckpt": str(weight), "world_size": 2,
                                "total_steps": 11494, "plan_meta": {"plan_contract_fp": "fp"},
                                "config_fingerprint": "cfg", "ema_ckpt_sha256": sha256(b"weights").hexdigest()})
    (local / "FIT_COMPLETE.json").write_bytes(receipt)
    report = durable / "run_FIT_COMPLETE.json"
    report.write_bytes(receipt)
    target = local / "run_final_fullstate.pt"
    target.write_bytes(b"must survive")
    with pytest.raises(ValueError):
        mirror_pilot(cfg, receipt)
    remote.write_bytes(weight.read_bytes())
    report.write_bytes(b"{}")
    with pytest.raises(ValueError):
        mirror_pilot(cfg, receipt)
    report.write_bytes(receipt)
    pin = pins.pin("anchor", target_path=target, holder="resume", reason="pending")
    with pytest.raises(ValueError, match="Pinned"):
        mirror_pilot(cfg, receipt)
    check(pins.unpin(pin))
    alias = local / "preserved.pt"
    alias.hardlink_to(target)
    with pytest.raises(ValueError, match="unsafe"):
        mirror_pilot(cfg, receipt)
    alias.unlink()
    check(not mirror_pilot({**cfg, "discard": False}, receipt)["discarded"] and target.exists())
    check(mirror_pilot(cfg, receipt)["remote_commit"] == "unknown" and not target.exists())


def test_cart_clusters_and_mismatched_clocks(tmp_path):
    rows = np.arange(6)
    zeros = np.zeros(6)
    left, right = tmp_path / "before", tmp_path / "after"
    for folder in (left, right):
        folder.mkdir()
    data = {"row_id": rows, "client_id": [1, 1, 1, 1, 2, 3], "anchor_ts_ms": rows, "ord_ts_ms": rows + 1,
            "cart_len": rows + 1, "scored_mask": rows >= 0, "pr20": zeros, "pr200": zeros, "hit20": zeros,
            "hit200": zeros, "leak20": zeros, "leak200": zeros}
    np.savez(left / "a_scores.npz", **data)
    np.savez(right / "b_scores.npz", **{**data, "pr20": zeros + .125})
    result = cart_bootstrap(left, right)
    check(result["all"]["n_clients"] == 3 and result["all"]["metrics"]["PR@20"]["delta_pp"] == 12.5)
    check(result["b_1_2"]["reason"] == "insufficient_clients")
    for option in ({"ord_ts_ms": rows + 2}, {"leak20": zeros + 1}, {"scored_mask": rows > 0}):
        np.savez(right / "b_scores.npz", **{**data, **option})
        with pytest.raises(ValueError):
            cart_bootstrap(left, right)


def test_preserve_exact_anchor_stop(tmp_path):
    receipt = _checkpoint(tmp_path, 8000)
    pins = ml.ArtifactPinRegistry(tmp_path / "pins.sqlite")
    dest = tmp_path / "anchor_step8000_preserved.pt"
    (tmp_path / "STOPPED_AFTER_STEP.json").write_text(json.dumps({
        "stopped_at_step": 8000, "fullstate_ckpt": receipt.path, "config_fingerprint": "config",
        "plan_contract_fp": "plan",
    }))
    with pytest.raises(ValueError):
        pins.preserve_stop(receipt, step=4000, destination=dest, holder="prefix")
    pin = pins.preserve_stop(receipt, step=8000, destination=dest, holder="prefix")
    check(dest.samefile(receipt.path) and len(pins.active_pins(receipt.sha256)) == 1)
    check(pins.preserve_stop(receipt, step=8000, destination=dest, holder="prefix") == pin)
    with pytest.raises(ProtocolError):
        pins.cleanup_target("other", dest)
    Path(receipt.path).unlink()
    check(sha256(dest.read_bytes()).hexdigest() == receipt.sha256)


def test_pilot_expanded_cart_guard(tmp_path):
    import sys

    evidence = pack._selftest_context()
    evidence["cart_cases"][0].update(before_size=65, after_size=64)
    check(not ml.cpu_guards(evidence).accepted)
    check(ml.cpu_guards(evidence, cart_cap=64).accepted)
    src = tmp_path / "driver.py"
    src.write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        f"ev = {json.dumps(evidence)!r}\n"
        "data = json.loads(ev)\n"
        "data['input_digest'] = os.environ['LOOPLAB_INPUT_DIGEST']\n"
        "data['source_digest'] = os.environ['LOOPLAB_SOURCE_DIGEST']\n"
        "Path(os.environ['LOOPLAB_PREFLIGHT_EVIDENCE']).write_text(json.dumps(data))\n"
    )
    frozen = {"driver.py": src}
    src_digest = d.content_digest(ml.sha256_manifest(frozen))
    denied, _ = ml.run_cpu_preflight(
        (sys.executable, str(src)), cwd=tmp_path, input_digest="a" * 64, timeout_s=10,
        expected_source_digest=src_digest, frozen_sources=frozen, cart_cap=32,
    )
    accepted, _ = ml.run_cpu_preflight(
        (sys.executable, str(src)), cwd=tmp_path, input_digest="a" * 64, timeout_s=10,
        expected_source_digest=src_digest, frozen_sources=frozen, cart_cap=64,
    )
    check(not denied.accepted and accepted.accepted)
    evidence["cart_cases"][0]["future_hits"] = 1
    check(not ml.cpu_guards(evidence, cart_cap=64).accepted)


def test_param_groups_digest_across_soa_plans_and_group_moves(tmp_path):
    base_manifest = {
        "FROZEN_ALL": ["item_bias", "query_bias", "qwen.embed_tokens.weight"],
        "SHARED": ["trunk.w1", "trunk.w2"], "REC_SHARED": ["rec.w"],
        "IC_HEAD": ["ic.w"], "NB_HEAD": ["nb.w"], "QUERY_HEAD": ["q.w"],
    }
    flat = tmp_path / "flat.json"
    anchor = tmp_path / "anchor_manifest.json"
    w33b = tmp_path / "w33b_manifest.json"
    moved = tmp_path / "moved_manifest.json"
    flat.write_text(json.dumps(base_manifest))
    anchor.write_text(json.dumps({"plan_meta": {"plan_contract_fp": "fp_a"}, "manifest": base_manifest}))
    w33b.write_text(json.dumps({
        "plan_meta": {"plan_contract_fp": "fp_b", "X_total_ro_planned": 23540506},
        "task_lr_shares": {"p_ic": 0.41}, "manifest": base_manifest,
    }))
    moved.write_text(json.dumps({
        "plan_meta": {"plan_contract_fp": "fp_b"},
        "manifest": {**base_manifest, "SHARED": ["trunk.w1"], "IC_HEAD": ["ic.w", "trunk.w2"]},
    }))
    expected = ml.param_groups_digest(flat)
    check(ml.param_groups_digest(anchor, expected_plan_fp="fp_a") == expected)
    check(ml.param_groups_digest(w33b, expected_plan_fp="fp_b") == expected)
    check(ml.param_groups_digest(moved, expected_plan_fp="fp_b") != expected)
    with pytest.raises(ValueError, match="different SoA plan"):
        ml.param_groups_digest(w33b, expected_plan_fp="fp_a")


def test_sla_fused_bf16_hold_verdict_and_strict_gates(tmp_path, monkeypatch):
    import sys
    from looplab.packs.samokat_ut1 import open8, pilot_worker

    ckpt = tmp_path / "cand.pt"
    ckpt.write_bytes(b"weights")
    sha = sha256(b"weights").hexdigest()
    receipt = {"path": str(ckpt), "sha256": sha}
    keys = [f"{r}_L{cap}" for r in ("rec", "query", "live_cart") for cap in (192, 1024)]
    base_sla = {
        "checkpoint_sha256": sha, "mode": "full-graph", "n_iters": 500, "device": "cuda",
        "fp8_trunk": False, "fused_bf16_trunk": True, "fallback_count": 0,
        "matrix_complete": True, "forward_chaining_priors_verified": True,
        "stress_query_oot_pass": True, "qwen_layer_count": 24,
        "benchmark_pass": False, "certified_sla_pass": False,
        "aba_isolation": {k: {"exact_id_match": True, "max_score_diff": 0} for k in keys},
        "results": {
            k: {
                "p95_ms": 11.25, "n_iters": 500,
                **({"mean_eff_len_unrounded": 1024.0} if k == "query_L1024" else {}),
            }
            for k in keys
        },
        "parity": {
            k: {
                "n_verified": 500, "cart_and_ban_leaks": 0, "exact_topk_matches_vs_bf16_eager": 2,
                "fused_bf16_graph_vs_nongraph_exact": 500, "fused_bf16_graph_vs_nongraph_max_abs_diff": 0,
                "mean_top5_overlap_pct": 99.6, "mean_top20_overlap_pct": 99.8,
                **(
                    {
                        "top5_overlap_ic": 99.6, "top5_overlap_nb": 99.7,
                        "top20_overlap_ic": 99.5, "top20_overlap_nb": 99.8,
                    }
                    if k.startswith("rec_")
                    else {}
                ),
            }
            for k in keys
        },
    }
    work = tmp_path / "work"
    bench = work / "ut1/c51_prep/bench_ut1_v40_honest_e2e_sla_v2.py"
    bench.parent.mkdir(parents=True)
    payload_file = tmp_path / "sla_payload.json"
    rc_file = tmp_path / "sla_rc.txt"
    bench.write_text(
        "import sys\nfrom pathlib import Path\n"
        f"Path('sla.json').write_bytes(Path({str(payload_file)!r}).read_bytes())\n"
        f"sys.exit(int(Path({str(rc_file)!r}).read_text()))\n"
    )
    cfg = {"python": sys.executable, "indices": "0,1", "priors": str(tmp_path), "timeline": str(tmp_path),
           "query": str(tmp_path), "cart": str(tmp_path / "cart.npz")}
    monkeypatch.chdir(work)
    monkeypatch.setenv("LOOPLAB_GPU_INDICES", "0")

    payload_file.write_text(json.dumps(base_sla))
    rc_file.write_text("1")
    pilot_worker._sla(cfg, receipt)
    check(json.loads((work / "sla.json").read_text())["certified_sla_pass"] is False)

    # Certified fused-BF16 PASS (500/500 graph exact + >=99.5% overlap + stress length >=1020) succeeds on rc=0.
    fused_pass = {
        **base_sla,
        "benchmark_pass": True,
        "certified_sla_pass": True,
        "results": {
            **base_sla["results"],
            "query_L1024": {"p95_ms": 18.55, "n_iters": 500, "mean_eff_len_unrounded": 1024.0},
        },
    }
    payload_file.write_text(json.dumps(fused_pass))
    rc_file.write_text("0")
    pilot_worker._sla(cfg, receipt)
    check(json.loads((work / "sla.json").read_text())["certified_sla_pass"] is True)

    # Configurable Wave 34 query_L1024 p95 limit (19.2 ms) passes at 18.55 ms and rejects 19.35 ms.
    strict_cfg = {**cfg, "query_l1024_p95_max_ms": 19.2}
    pilot_worker._sla(strict_cfg, receipt)
    over_strict = {
        **fused_pass,
        "results": {
            **fused_pass["results"],
            "query_L1024": {"p95_ms": 19.35, "n_iters": 500, "mean_eff_len_unrounded": 1024.0},
        },
    }
    payload_file.write_text(json.dumps(over_strict))
    with pytest.raises(ValueError, match="cert500"):
        pilot_worker._sla(strict_cfg, receipt)

    # Zero exit without certified_sla_pass=True is contradictory and rejected.
    payload_file.write_text(json.dumps(base_sla))
    rc_file.write_text("0")
    with pytest.raises(ValueError, match="cert500"):
        pilot_worker._sla(cfg, receipt)

    rc_file.write_text("1")
    missing_stress = {k: v for k, v in fused_pass.items() if k != "stress_query_oot_pass"}
    missing_layers = {k: v for k, v in fused_pass.items() if k != "qwen_layer_count"}
    missing_qlen = {
        **fused_pass,
        "results": {**fused_pass["results"], "query_L1024": {"p95_ms": 18.55, "n_iters": 500}},
    }
    missing_rec_split = {
        **fused_pass,
        "parity": {
            **fused_pass["parity"],
            "rec_L1024": {k: v for k, v in fused_pass["parity"]["rec_L1024"].items() if k != "top20_overlap_nb"},
        },
    }
    for bad in (
        {**base_sla, "results": {**base_sla["results"], "query_L1024": {
            "p95_ms": 20.5, "n_iters": 500, "mean_eff_len_unrounded": 1024.0}}},
        {**fused_pass, "results": {**fused_pass["results"], "query_L1024": {
            "p95_ms": 12.0, "n_iters": 500, "mean_eff_len_unrounded": 448.6}}},
        {**fused_pass, "stress_query_oot_pass": False},
        missing_stress,
        {**fused_pass, "qwen_layer_count": 12},
        missing_layers,
        missing_qlen,
        missing_rec_split,
        {**base_sla, "parity": {**base_sla["parity"], "rec_L192": {
            **base_sla["parity"]["rec_L192"], "fused_bf16_graph_vs_nongraph_exact": 499}}},
        {**base_sla, "parity": {**base_sla["parity"], "rec_L192": {
            **base_sla["parity"]["rec_L192"], "mean_top20_overlap_pct": 99.4}}},
        {**fused_pass, "parity": {**fused_pass["parity"], "rec_L192": {
            **fused_pass["parity"]["rec_L192"], "top20_overlap_nb": 99.2}}},
        {**base_sla, "forward_chaining_priors_verified": False},
    ):
        payload_file.write_text(json.dumps(bad))
        with pytest.raises(ValueError, match="cert500"):
            pilot_worker._sla(cfg, receipt)

    # Symlink to protected NEW19 path is rejected by open8.public_only.
    secret_dir = tmp_path / "eval_new19_hidden"
    secret_dir.mkdir()
    innocent_link = tmp_path / "public_alias"
    innocent_link.symlink_to(secret_dir)
    with pytest.raises(ValueError, match="Protected releases"):
        open8.public_only({"timeline": str(innocent_link)})

    # Verify open8.verdict emits HOLD_SLA when certified_sla_pass is False.
    verdict_dir = tmp_path / "verdict_case"
    verdict_dir.mkdir()
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    data = recipe(verdict_dir)
    v_common = data["common"]
    preds = Path(v_common["root"]) / "scores/preds"
    for arm_name, arm_path in ((v_common["anchor"], v_common["anchor_path"]), ("cand_ema", str(ckpt))):
        batch = tmp_path / f"{arm_name}.json"
        batch.write_text(json.dumps(manifest({**v_common, "predictions": str(preds)}, arm_name, False)))
        import subprocess
        subprocess.run([v_common["torchrun"], "--manifest-json", str(batch), "--ckpt-path", arm_path], check=True)
    monkeypatch.chdir(Path(data["arms"][0]["workspace"]))
    v_cfg = {**v_common, "predictions": str(preds), "arm": "cand_ema", "controls": {}}
    scores = {"cand_ema": {"sha256": sha, "full": False,
                           "files": open8.inventory(preds / "cand_ema", sha, full=False)}}
    out_verdict = open8.verdict(v_cfg, scores, base_sla)
    check(out_verdict["decision"] == "HOLD_SLA")


def test_pilot_argument_injection_inline_flags_and_pin_aliases(tmp_path):
    from looplab.packs.samokat_ut1 import open8

    data = recipe(tmp_path)
    a, b = data["arms"]
    common = data["common"]
    for bad_name in ("-arm", "--allow-banned-leak", "--allow-cart-leak", "sla"):
        with pytest.raises(ValueError):
            plan_pair({**data, "arms": [{**a, "arm": bad_name}, b]})
        with pytest.raises(ValueError):
            manifest({**common, "predictions": str(tmp_path)}, bad_name, False)
        with pytest.raises(ValueError):
            open8.verdict({**common, "predictions": str(tmp_path), "arm": bad_name, "controls": {}}, {}, {})

    for inline_flag in ("--replenishment-cycle-npz=/tmp/x.npz", "--replenishment_cycle_npz=/tmp/x.npz"):
        with pytest.raises(ValueError, match="replenishment"):
            plan_pair({**data, "arms": [a, {**b, "switches": [*b["switches"], inline_flag]}]})

    with pytest.raises(ValueError, match="checksum"):
        plan_pair({**data, "arms": [a, {**b, "checksums": {"relative/path.npz": "a" * 64}}]})

    full_plans = plan_pair({
        **data, "common": {**common, "profile": "full_05b_2gpu"},
        "arms": [{**a, "switches": [*a["switches"], "--live-cart-max-skus=64"]}, b],
    })
    check(full_plans[a["arm"]][0].timeout_s == 72000)

    # Pin via symlinked directory alias must still block disposable fullstate pruning.
    real_out = tmp_path / "real_out"
    real_out.mkdir()
    alias_out = tmp_path / "alias_out"
    alias_out.symlink_to(real_out, target_is_directory=True)
    ckpt = real_out / "run_step8000_fullstate.pt"
    ckpt.write_bytes(b"pinned_state")
    pins = ml.ArtifactPinRegistry(tmp_path / "alias_pins.sqlite")
    pins.pin("custom_pin", holder="branch", reason="keep", target_path=alias_out / ckpt.name)
    with pytest.raises(ValueError, match="Pinned"):
        pins.prune_disposable_fullstates(real_out, run_name="run", arm_name="arm")
    check(ckpt.exists())


def test_p0_1_blade_code_digest_auto_version_and_probe_digest_repro(tmp_path: Path, monkeypatch) -> None:
    from looplab.blades.pipeline_view import format_pipeline, pipeline_view
    from looplab.packs.samokat_ut1 import composition

    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    state = tmp_path / "state"
    inv = ml.simulated_h200_inventory()

    initial_digest = pack.code_digest()
    expected_ver = f"2.1.0-{initial_digest[:12]}"
    assert expected_ver == pack.PACK_VERSION

    with composition.build_runtime(state, studies=frozenset({"ml"}), volatile_demo=True, inventory_provider=inv) as lab:
        started = lab.service.start(
            c.StartCommand(
                create_spec=c.CreateStudySpec("ml", "ranking"),
                domain="recsys",
                preset="heavy-gpu-ddp",
                protocol=c.ProtocolSpec(eval_contracts=(d.EvalContract("open", "c1", "val_explore", "rec"),)),
            ),
            lab.owner,
        )
        assert started.error is None
        old_rev = lab.service.status(c.StatusCommand("ml", "full"), lab.owner).revisions[0]
        old_versions = {m.blade_id: m.version for m in old_rev.blade_manifests if m.blade_id.startswith("ut1-")}
        assert len(old_versions) == 4
        assert all(v == pack.PACK_VERSION for v in old_versions.values())

    new_digest = sha256(b"modified-pack-handler").hexdigest()
    new_version = f"2.1.0-{new_digest[:12]}"
    monkeypatch.setattr(pack, "code_digest", lambda: new_digest)
    monkeypatch.setattr(pack, "PACK_VERSION", new_version)

    with composition.build_runtime(state, studies=frozenset({"ml"}), volatile_demo=True, inventory_provider=inv) as lab:
        snap = lab.service.status(c.StatusCommand("ml", "full"), lab.owner)
        view = pipeline_view(lab.blades, d.PolicySnapshot(snap.revisions[-1]), namespace_id=lab.namespace_id)
        ut1_items = [
            item
            for shelf in view["shelves"]
            for item in shelf["blades"]
            if item["id"].startswith("ut1-")
        ]
        assert ut1_items and all(item["adapter_bound"] is False for item in ut1_items)
        assert view["warnings"] and "ll amend" in format_pipeline(view)

        amended = lab.service.submit(
            c.SubmitAmend("ml", c.AmendPayload("upgrade ut1 blades", preset="heavy-gpu-ddp"), protocol_rev=1),
            lab.owner,
        )
        assert amended.error is None
        snap2 = lab.service.status(c.StatusCommand("ml", "full"), lab.owner)
        view2 = pipeline_view(lab.blades, d.PolicySnapshot(snap2.revisions[-1]), namespace_id=lab.namespace_id)
        ut1_items2 = [
            item
            for shelf in view2["shelves"]
            for item in shelf["blades"]
            if item["id"].startswith("ut1-")
        ]
        assert all(item["version"] == new_version and item["adapter_bound"] is True for item in ut1_items2)
        assert not view2.get("warnings")


def test_p0_2_sla_19p2_propagation_fail_closed_hold_and_overlap_scale(tmp_path: Path, monkeypatch) -> None:
    import sys

    from looplab.packs.samokat_ut1 import pilot_worker

    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    ckpt = tmp_path / "cand.pt"
    ckpt.write_bytes(b"weights")
    sha = sha256(b"weights").hexdigest()
    receipt = {"path": str(ckpt), "sha256": sha}
    keys = [f"{r}_L{cap}" for r in ("rec", "query", "live_cart") for cap in (192, 1024)]

    work = tmp_path / "work"
    bench = work / "ut1/c51_prep/bench_ut1_v40_honest_e2e_sla_v2.py"
    bench.parent.mkdir(parents=True)
    argv_out = tmp_path / "argv.json"
    payload_file = tmp_path / "sla_payload.json"
    rc_file = tmp_path / "sla_rc.txt"
    bench.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        f"Path({str(argv_out)!r}).write_text(json.dumps(sys.argv))\n"
        f"Path('sla.json').write_bytes(Path({str(payload_file)!r}).read_bytes())\n"
        f"sys.exit(int(Path({str(rc_file)!r}).read_text()))\n"
    )

    def make_sla(
        *, q_p95: float, q_budget: float = 19.2, cert_pass: bool = True, ic_pct: float = 99.7, ic_frac: float = 0.997,
    ):
        return {
            "checkpoint_sha256": sha,
            "mode": "full-graph",
            "n_iters": 500,
            "device": "cuda",
            "fp8_trunk": False,
            "fused_bf16_trunk": True,
            "fallback_count": 0,
            "matrix_complete": True,
            "forward_chaining_priors_verified": True,
            "stress_query_oot_pass": True,
            "qwen_layer_count": 24,
            "query_l1024_sla_ms": q_budget,
            "benchmark_pass": cert_pass,
            "certified_sla_pass": cert_pass,
            "aba_isolation": {k: {"exact_id_match": True, "max_score_diff": 0} for k in keys},
            "results": {
                k: {
                    "p95_ms": q_p95 if k == "query_L1024" else 11.2,
                    "n_iters": 500,
                    **({"mean_eff_len_unrounded": 1024.0} if k == "query_L1024" else {}),
                }
                for k in keys
            },
            "parity": {
                k: {
                    "n_verified": 500,
                    "cart_and_ban_leaks": 0,
                    "exact_topk_matches_vs_bf16_eager": 4,
                    "fused_bf16_graph_vs_nongraph_exact": 500,
                    "fused_bf16_graph_vs_nongraph_max_abs_diff": 0,
                    "mean_top5_overlap_pct": 99.7,
                    "mean_top20_overlap_pct": 99.8,
                    **(
                        {
                            "mean_top5_overlap_ic_pct": ic_pct,
                            "mean_top5_overlap_nb_pct": 99.8,
                            "mean_top20_overlap_ic_pct": 99.7,
                            "mean_top20_overlap_nb_pct": 99.8,
                            "top5_overlap_ic": ic_frac,
                            "top5_overlap_nb": 0.998,
                            "top20_overlap_ic": 0.997,
                            "top20_overlap_nb": 0.998,
                        }
                        if k.startswith("rec_")
                        else {}
                    ),
                }
                for k in keys
            },
        }

    monkeypatch.chdir(work)
    monkeypatch.setenv("LOOPLAB_GPU_INDICES", "2")
    cfg = {
        "python": sys.executable,
        "indices": "",
        "query_l1024_p95_max_ms": 19.2,
        "priors": str(tmp_path),
        "timeline": str(tmp_path),
        "query": str(tmp_path),
        "cart": str(tmp_path / "cart.npz"),
    }

    payload_file.write_text(json.dumps(make_sla(q_p95=18.85, q_budget=19.2, cert_pass=True)))
    rc_file.write_text("0")
    pilot_worker._sla(cfg, receipt)
    recorded_argv = json.loads(argv_out.read_text())
    idx = recorded_argv.index("--query-l1024-sla-ms")
    assert recorded_argv[idx + 1] == "19.2"

    payload_file.write_text(json.dumps(make_sla(q_p95=18.85, q_budget=20.0, cert_pass=True)))
    with pytest.raises(ValueError, match="query_l1024_sla_ms mismatch"):
        pilot_worker._sla(cfg, receipt)

    payload_file.write_text(json.dumps(make_sla(q_p95=19.35, q_budget=19.2, cert_pass=False)))
    rc_file.write_text("1")
    with pytest.raises(ValueError, match="cert500"):
        pilot_worker._sla(cfg, receipt)

    pilot_worker._sla({**cfg, "sla_mode": "hold"}, receipt)
    payload_file.write_text(json.dumps(make_sla(q_p95=19.35, q_budget=19.2, cert_pass=True)))
    with pytest.raises(ValueError, match="cert500"):
        pilot_worker._sla({**cfg, "sla_mode": "hold"}, receipt)

    bad_overlap = make_sla(q_p95=18.5, q_budget=19.2, cert_pass=True, ic_pct=0.996, ic_frac=0.996)
    payload_file.write_text(json.dumps(bad_overlap))
    rc_file.write_text("0")
    with pytest.raises(ValueError, match="cert500"):
        pilot_worker._sla(cfg, receipt)


def test_p0_3_4_single_arm_dynamic_gpus_multi_parent_compare_to_and_h2h(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    import sys

    from looplab.packs.samokat_ut1 import composition, open8
    from looplab.packs.samokat_ut1.pilots import main as pilots_main

    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    data = recipe(tmp_path)
    state = tmp_path / "engine"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state))
    common = data["common"]
    preds = tmp_path / "scores/preds"

    parent_ckpt = tmp_path / "parent_s4a.pt"
    parent_ckpt.write_bytes(b"parent_s4a_weights")
    parent_sha = sha256(parent_ckpt.read_bytes()).hexdigest()
    for ref_arm, ref_ckpt in ((common["anchor"], common["anchor_path"]), ("parent_s4a_ema", str(parent_ckpt))):
        batch = tmp_path / f"{ref_arm}_manifest.json"
        batch.write_text(json.dumps(open8.manifest({**common, "predictions": str(preds)}, ref_arm, False)))
        subprocess.run([common["torchrun"], "--manifest-json", str(batch), "--ckpt-path", ref_ckpt], check=True)

    single_arm = {**data["arms"][1], "arm": "single_cand_ema", "run": "single_cand"}
    (tmp_path / "single_cand_ema").mkdir()
    single_common = {
        k: v for k, v in common.items() if k not in {"anchor", "anchor_path", "anchor_sha"}
    }
    single_common.update(
        query_l1024_p95_max_ms=19.2,
        sla_quiet_host=True,
        compare_to=[
            {"arm": common["anchor"], "sha256": common["anchor_sha"]},
            {"arm": "parent_s4a_ema", "sha256": parent_sha},
        ],
        decision_policy={"min_sig_wins": 0, "max_sig_losses": 0},
    )
    single_recipe = {"study_id": "ml", "common": single_common, "arms": [single_arm]}
    planned = plan_pair(single_recipe)
    assert list(planned) == ["single_cand_ema"]
    assert planned["single_cand_ema"][0].resources.gpu_indices == ()
    assert planned["single_cand_ema"][3].resources.node_exclusive is True

    with composition.build_runtime(
        state, studies=frozenset({"ml"}), volatile_demo=True, inventory_provider=ml.simulated_h200_inventory(),
    ) as lab:
        client = LoopLabClient(lab.service, lab.owner)
        assert not lab.service.start(
            c.StartCommand(
                create_spec=c.CreateStudySpec("ml", "training"),
                domain="recsys",
                preset="heavy-gpu-ddp",
                protocol=c.ProtocolSpec(
                    eval_contracts=(d.EvalContract("open", "c1", "val_explore", "rec"),),
                    device_hours_cap=80,
                ),
            ),
            lab.owner,
        ).error

        blocker_gate = tmp_path / "hold_01"
        blocker_spec = d.StageSpec(
            "busy01",
            "fit",
            ("sh", "-c", f'while [ ! -e "{blocker_gate}" ]; do sleep 0.02; done'),
            resources=ml.h200(2, gpu_indices=(0, 1)),
            timeout_s=60,
        )
        assert not lab.service.submit(
            c.SubmitExperiment(
                "ml",
                c.ExperimentPayload(
                    "blocker", "blocker", "blocker", "open", "src", d.content_digest((blocker_spec,)),
                    (blocker_spec,), estimated_device_hours=1.0,
                ),
            ),
            lab.owner,
        ).error
        wait(
            lab,
            lambda: any(
                a.attempt_id == "blocker" and a.state == d.AttemptState.RUNNING for a in snapshot(lab).attempts
            ),
        )

        sub = submit_pair(single_recipe, client=client)
        assert sub["released"] == ["single_cand_ema"]
        try:
            wait(lab, lambda: (tmp_path / "single_cand_ema" / "started").exists())
            started_info = json.loads((tmp_path / "single_cand_ema" / "started").read_text())
            assert started_info[0] == "2,3"
        finally:
            (tmp_path / "release").touch()
            blocker_gate.touch()

        wait(lab, lambda: all(a.state == d.AttemptState.SUCCEEDED for a in snapshot(lab).attempts))
        st = pair_status(single_recipe, client=client)
        assert st["complete"] is True
        v = st["arms"]["single_cand_ema"]["verdict"]
        assert set(v["comparisons"]) == {common["anchor"], "parent_s4a_ema"}
        assert set(v["quality_summary"]) == {common["anchor"], "parent_s4a_ema"}
        assert v["sla"]["query_l1024_sla_ms"] == 19.2
        assert v["decision"] == "PROMOTE_CANDIDATE"

    recipe_path = tmp_path / "single_recipe.json"
    recipe_path.write_text(json.dumps(single_recipe))
    monkeypatch.setattr(
        sys, "argv", ["pilots", str(recipe_path), "--head-to-head", "single_cand_ema", "parent_s4a_ema"],
    )
    assert pilots_main() == 0

    examples_dir = Path(pack.__file__).resolve().parent / "examples"
    for name, expected_len in (("single.json", 1), ("pair.json", 2)):
        tpl = json.loads((examples_dir / name).read_text(encoding="utf-8"))
        assert len(plan_pair(tpl)) == expected_len
