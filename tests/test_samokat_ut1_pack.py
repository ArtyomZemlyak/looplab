from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import entry_points
from pathlib import Path
import sqlite3

import pytest

from looplab.adapters.delivery.confluence_plugin import ConfluencePublisher, Page
from looplab.adapters.delivery.outbox_publisher import (
    ApprovalSelection, PublicationOutbox, PublicationStatus,
)
from looplab.adapters.isolation.protected_vault import ProtectedSigner, ProtectedVault
from looplab.packs import samokat_ut1 as pack
from looplab.packs.samokat_ut1 import ml_pipeline as ml, reporting_governance as reporting, research_redteam as research
from looplab.protocol import commands as c, dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

from .test_clients_and_delivery import _Confluence


def test_cpu_guards_and_wave_policies():
    evidence = pack._selftest_context()
    assert ml.cpu_guards(evidence).accepted
    evidence["causal_cases"][0]["features"][0]["available_time"] = 2
    assert not ml.cpu_guards(evidence).accepted
    evidence = pack._selftest_context()
    evidence["frozen_steps"][-1] = {**evidence["frozen_steps"][-1], "tensor-3": "changed"}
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
            registered=lambda bound: any(row.protected_binding == bound for row in runtime.service.status(
                c.StatusCommand("locked", "full"), actor,
            ).experiments),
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

        def write(body):
            return runtime.artifacts.put(d.BlobPut(), (body,), actor).ref

        receipt = vault.disclose(actor, binding, write)
        assert runtime.service.submit(c.SubmitDisclosure("locked", replace(receipt, signature="fake")), actor).error
        assert runtime.service.submit(c.SubmitDisclosure("locked", receipt), actor).error is None
        assert runtime.service.wait(c.WaitCommand(("hidden",), timeout_s=0), actor)["settled"] == ["hidden"]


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


def test_redteam_requires_four_reviews_before_carbon():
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

    panel = research.RedTeam(waves, roles, wait=waves.wait, verify=verify, archive=archive)
    when = datetime(2026, 12, 8, 8, tzinfo=timezone.utc)
    claim = d.ClaimToken("review", 1, "worker", when)
    slot = research.cycle_id("ns", "study", when)
    inputs = {"protocol_rev": 1, "input_hashes": ["source"], "registry_heads": ["head"], "evidence_refs": ["evidence"]}
    waves.incomplete = True
    with pytest.raises(ProtocolError):
        panel.run(slot, inputs, claim, timeout_s=5, budget_usd=1)
    assert [len(row.invocations) for row in waves.orders] == [4]
    waves.orders.clear()
    waves.incomplete = False
    panel.run(slot, inputs, claim, timeout_s=5, budget_usd=1)
    assert [len(row.invocations) for row in waves.orders] == [4, 1, 4, 1]
    assert len(members) == 10 and len({row.session for row in members}) == 10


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
        payload = c.ExperimentPayload("exp", "attempt", "arm", "open", "src", "cfg", (
            d.StageSpec("fit", "fit", ("test",), resources=ml.h200(2)),
        ))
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
                evidence[digest] = {**pack._selftest_context(), "input_digest": digest}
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
    retry = queue.offer(replace(envelope, protocol_rev=2), {"tag": 2})
    assert retry == first
    cycle, snapshot = queue.claim("ns", "ml")
    assert snapshot == {"tag": 1, "protocol_rev": 1}
    for hours in (8, 16):
        next_envelope = replace(envelope, context={**envelope.context, "window": slot + 60 * hours})
        newest = queue.offer(next_envelope, {"tag": hours})
    assert queue.claim("ns", "ml") is None
    queue.record(cycle, d.ArtifactRef("finished"))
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
