"""Tests for universal primitives generalized from domain-specific workflows."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore
from looplab.adapters.compute.telemetry import assess_gpu_efficiency, parse_gpu_telemetry
from looplab.adapters.delivery.outbox_publisher import ApprovalSelection, PublicationOutbox
from looplab.adapters.knowledge.sqlite_kg import SQLiteKnowledgeStore
from looplab.packs.preflight import (
    causal_cpu_gate,
    load_param_contract,
    matches_contract,
    open_loop_capacity_gate,
    packing_invariance,
    param_groups_digest,
    train_eval_contract_parity,
)
from looplab.packs.publish import (
    PublicationBundleCoordinator,
    RegistryConflict,
    RegistryJournal,
    publication_draft,
    sync_mirrors,
    update_memory,
    verify_attachments,
)
from looplab.packs.review import (
    PanelConfig,
    ReviewPanel,
    ReviewQueue,
    RoleProfile,
    cycle_id,
    deep_research,
    role_output_verifier,
    verify_source,
)
from looplab.packs.trust import paired_scoring
from looplab.packs.upstream import (
    ArtifactPinRegistry,
    HybridContinuationPassport,
    VerifiedCheckpointReceipt,
    can_prune_local_checkpoint,
    inspect_fullstate_zip_metadata,
    select_latest_verified_checkpoint,
    sha256_manifest,
    validate_hybrid_continuation,
    verify_checkpoint,
    verify_object_store_release,
)
from looplab.protocol import dto as d
from looplab.protocol.errors import ProtocolError
from looplab.runtime.multi_arm import build_arm_resources, override_argv_flags, plan_multi_arm


def _make_torch_zip(path: Path, payload: bytes = b"tensor-bytes") -> VerifiedCheckpointReceipt:
    with ZipFile(path, "w") as archive:
        archive.writestr("archive/data.pkl", b"pickle-stub")
        archive.writestr("archive/version", b"3\n")
        archive.writestr("archive/data/0", payload)
    raw = path.read_bytes()
    return VerifiedCheckpointReceipt(
        global_step=1000,
        ema_n_upd=1000,
        world_size=8,
        file_size=len(raw),
        sha256=sha256(raw).hexdigest(),
        config_fingerprint="cfg-v1",
        plan_contract_fp="plan-v1",
        path=str(path),
        verified_utc="2026-12-17T00:00:00Z",
        zip_valid=True,
        rng_ranks=tuple(range(8)),
    )


def test_universal_fullstate_and_pins(tmp_path: Path) -> None:
    ckpt = tmp_path / "run_step1000_fullstate.pt"
    receipt = _make_torch_zip(ckpt)
    assert receipt.valid()
    assert inspect_fullstate_zip_metadata(ckpt)["zip_valid"] is True
    assert verify_checkpoint(ckpt, receipt) is True

    sidecar = Path(str(ckpt) + ".verified.json")
    sidecar.write_bytes(d.canonical_json(receipt))
    chosen_path, step = select_latest_verified_checkpoint([ckpt], min_step=500, world_size=8)
    assert chosen_path == ckpt and step == 1000

    mirror = tmp_path / "durable_step1000_fullstate.pt"
    mirror_receipt = _make_torch_zip(mirror)
    ok, _ = can_prune_local_checkpoint(
        receipt,
        mirror_receipt,
        storage_confirmation={
            "backend": "gs",
            "committed": True,
            "store_id": "bucket-1",
            "key": "ckpts/1000.pt",
            "version": "v1",
            "sha256": mirror_receipt.sha256,
            "size": mirror_receipt.file_size,
        },
    )
    assert ok is True

    pins = ArtifactPinRegistry(
        tmp_path / "pins.sqlite",
        confirm_storage=lambda r: {
            "backend": "s3",
            "committed": True,
            "store_id": "b",
            "key": "k",
            "version": "1",
            "sha256": r.sha256,
            "size": r.file_size,
        },
    )
    pin_id = pins.pin(receipt.sha256, holder="eval", reason="active evaluation", target_path=ckpt)
    with pytest.raises(ProtocolError):
        pins.cleanup_target(receipt.sha256, ckpt)
    assert pins.unpin(pin_id) is True
    assert pins.prune_checkpoint(receipt, mirror_receipt) is True
    assert not ckpt.exists() and mirror.exists()

    manifest = sha256_manifest({"ckpt.pt": mirror})
    owner = d.AccessContext("alice", "ns", "sess-1", "owner")
    approval = d.content_digest(("ns", "gs://bucket/rel", manifest))
    versions = verify_object_store_release(
        owner,
        "gs://bucket/rel",
        manifest,
        approval_digest=approval,
        readback=lambda _dest, name: {"version": "gen-42", **manifest[name]},
    )
    assert versions == {"ckpt.pt": "gen-42"}

    passport = HybridContinuationPassport(
        resume_step=1000,
        prefix_counters_by_rank={str(i): 125 for i in range(8)},
        new_plan_remaining_counts={"train": 5000},
        holdout_overlap_audit={
            "HOLDOUT_A": {"overlap_count": 0, "client_ids_checked": True, "personal_cutoffs_checked": True},
        },
    )
    validate_hybrid_continuation(passport, required_cohorts=("HOLDOUT_A",))


def test_gpu_telemetry_and_paired_scoring() -> None:
    dmon = "# gpu sm mem\n 0 18 12\n 1 22 15\n"
    devices = "0, GPU-A, 4096, 81920\n1, GPU-B, 4096, 81920\n"
    parsed = parse_gpu_telemetry(dmon, devices)
    eff = assess_gpu_efficiency(parsed, min_sm_pct=40, min_vram_ratio=0.15)
    assert eff["optimal"] is False and len(eff["warnings"]) == 2

    ctrl = [
        {"release": "r1", "mode": "eval", "cohort": "all", "endpoint": "acc", "row_key": f"q{i}",
         "gt": 1, "eligible": True, "cluster": f"u{i % 5}", "value": 0.50}
        for i in range(20)
    ]
    treat = [{**row, "value": 0.65} for row in ctrl]
    ci = paired_scoring(ctrl, treat, seed=7, replicates=200)
    assert ci[("r1", "eval", "all", "acc")]["delta"] == pytest.approx(0.15)


def test_universal_preflight_contracts(tmp_path: Path) -> None:
    manifest_file = tmp_path / "params.json"
    manifest_file.write_text(json.dumps({
        "FROZEN": ["backbone.w1", "backbone.w2"],
        "ADAPTER": ["lora.a", "lora.b"],
        "HEAD": ["cls.weight"],
    }), encoding="utf-8")
    contract = load_param_contract(manifest_file)
    assert len(param_groups_digest(manifest_file)) == 64
    evidence = {
        "frozen_tensor_names": ["backbone.w1", "backbone.w2"],
        "optimizer_tensors": ["lora.a", "lora.b", "cls.weight"],
        "param_manifest": {
            "expected_frozen_names": ["backbone.w1", "backbone.w2"],
            "expected_trainable_count": 3,
            "manifest_sha256": contract.manifest_sha256,
        },
    }
    assert matches_contract(evidence, contract, {"backbone.w1", "backbone.w2"}, {"lora.a", "lora.b", "cls.weight"})
    train_cfg = {
        "event_order": "asc", "max_input_length": 512, "max_output_length": 64,
        "readout": "topk", "vocabulary": "v1", "preprocessor": "p1", "cohort": "dev",
    }
    assert train_eval_contract_parity(train_cfg, dict(train_cfg)) is True
    assert packing_invariance({"units_checked": 16, "new_reach": 0, "max_logit_diff": 0.0, "top_k_match": True})
    assert causal_cpu_gate(
        [{
            "case": "future_leak",
            "cutoff": 100,
            "features": [{"event_time": 90, "available_time": 95, "scope": "allowed", "target_derived": False}],
            "baseline": {"features": "f", "candidates": "c", "order": "o", "prediction": "p"},
            "future_mutated": {"features": "f", "candidates": "c", "order": "o", "prediction": "p"},
            "input_before": "in1",
            "input_after": "in2",
        }],
        frozenset({"future_leak"}),
    )
    cap = open_loop_capacity_gate({
        "response_length_matched": True,
        "physical_n_minus_1_tested": True,
        "cold_cache_recovery_ok": True,
        "arrival_mode": "open_loop",
        "linear_extrapolation": False,
        "quantization": "bf16",
        "canary_duration_hours": 24.0,
        "canary_requests": 12000,
        "p95_ms": 14.2,
    }, max_p95_ms=20.0)
    assert cap.accepted is True


def test_multi_arm_topologies_and_demo() -> None:
    from examples.multi_arm_demo.run_demo import run_demo

    argv, applied = override_argv_flags(("python3", "train.py", "--lr", "0.01"), {"--lr": 0.05, "--epochs": 3})
    assert argv == ("python3", "train.py", "--lr", "0.05", "--epochs", "3")
    assert applied == {"--lr": "0.05", "--epochs": "3"}

    split_1_3 = build_arm_resources(topology="1+3", vendor="nvidia", quiet_host=True)
    assert split_1_3.accelerator_count == 4 and split_1_3.gpu_groups == (1, 3)
    assert split_1_3.reserve_node is True and split_1_3.exclusive is False

    plans = plan_multi_arm({
        "study_id": "s1",
        "eval_contract_id": "open",
        "common": {"argv": ["python3", "train.py"]},
        "arms": [
            {"arm_id": "arm_a", "topology": "1+3"},
            {"arm_id": "arm_b", "topology": "3+1"},
            {"arm_id": "arm_c", "topology": "10+10", "vendor": "rocm"},
        ],
    })
    assert set(plans) == {"arm_a", "arm_b", "arm_c"}
    assert plans["arm_c"][0].resources.accelerator_count == 20
    assert plans["arm_c"][0].resources.accelerator_vendor == "amd"

    demo_out = run_demo()
    assert demo_out["planned_arms"] == ["baseline_lr05", "fast_lr10", "conservative_lr01"]
    assert len(demo_out["results"]) == 3
    assert all(row["state"] == "SUCCEEDED" and "rmse" in row["metrics"] for row in demo_out["results"].values())


def test_universal_review_panel_and_publish_governance(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    owner = d.AccessContext("alice", "ns", "sess-1", "owner")
    artifacts = LocalCASArtifactStore(tmp_path / "cas")
    cid = cycle_id("ns", "study-1", datetime(2026, 12, 17, 16, 0, tzinfo=timezone.utc))
    queue = ReviewQueue(tmp_path / "review.sqlite")
    assert queue.offer(cid, "study-1", {"protocol_rev": 1}) is True
    assert queue.offer(cid, "study-1", {"protocol_rev": 1}) is False

    cfg = PanelConfig(
        reviewers={
            "code_reviewer": RoleProfile("provider_a", "model_a"),
            "stats_reviewer": RoleProfile("provider_b", "model_b"),
        },
        arbiter_role="lead_arbiter",
        arbiter=RoleProfile("provider_c", "model_c"),
        rounds=1,
    )
    verifier = role_output_verifier(
        artifacts, owner, roles=tuple(cfg.all_roles()), rounds=1, allowed_evidence_refs=frozenset({"ev-1"}),
    )

    class FakeWaves:
        def __init__(self) -> None:
            self.orders: dict[str, d.WaveOrder] = {}
            self.seq = 0

        def dispatch(self, order: d.WaveOrder, key: d.ActionKey) -> d.WaveRef:
            self.orders[order.wave_id] = order
            return d.WaveRef(order.wave_id)

        def wait(self, ref: d.WaveRef, _timeout: float) -> d.WaveReceipt:
            order = self.orders[ref.wave_id]
            obs = []
            for inv in order.invocations:
                self.seq += 1
                role = str(inv.envelope.context["role"])
                doc = {
                    "schema_version": "looplab-review/v1",
                    "role": role,
                    "cycle_id": str(inv.envelope.context["cycle_id"]),
                    "round": int(inv.envelope.context["round"]),
                    "input_digest": inv.envelope.input_digest,
                    "session": f"sess-{self.seq}",
                    "findings": [{
                        "claim": "Verified",
                        "evidence_refs": ["ev-1"],
                        "scope": "global",
                        "falsifier": "none",
                        "uncertainty": "low",
                    }],
                    "verification_gaps": [],
                }
                obs.append(d.AgentObservation(
                    d.AgentInvocationRef(f"inv-{self.seq}"), "SUCCEEDED",
                    output={"text": json.dumps(doc)}, evidence_ref=f"ev-{self.seq}",
                ))
            return d.WaveReceipt(ref, "SUCCEEDED", tuple(obs), manifest_ref="manifest-1")

    waves = FakeWaves()
    panel = ReviewPanel(
        waves,
        cfg,
        wait=waves.wait,
        verify=verifier,
        archive=lambda items: items[-1].ref,
    )
    claim = d.ClaimToken("ob-1", 1, "alice", "sess-1", "2026-12-17T20:00:00Z")
    archive_ref = panel.run(
        cid,
        {"protocol_rev": 1, "input_hashes": ["h1"], "registry_heads": ["r0"], "evidence_refs": ["ev-1"]},
        claim,
        timeout_s=60.0,
        budget_usd=2.0,
    )
    queue.complete(cid, archive_ref)
    assert queue.status(cid)["state"] == "COMPLETED"

    material = b"primary paper content"
    src_row = {
        "status": "VERIFIED_PRIMARY",
        "url": "https://example.org/paper.pdf",
        "material_sha256": sha256(material).hexdigest(),
        "primary_id": "arxiv:2601.00001",
        "version": "v1",
        "retrieved_utc": "2026-12-17T00:00:00Z",
        "locator": "Section 3",
        "claim": "c",
        "comparator": "b",
        "transfer_limits": "l",
        "query": "q",
    }
    assert verify_source(src_row, material) is True
    assert len(deep_research(
        [{"id": "cand-1", "scope": "s", "fingerprint": "fp1", "sources": [src_row]}],
        active=[],
        fetch=lambda _: material,
        decide=lambda _a, _b: "distinct",
    )) == 1

    # Publish governance: outbox + attachments + mirrors + registry + memory
    content = b"<p>Validated universal report</p>"
    stored = artifacts.put(d.BlobPut(media_type="text/html"), [content], owner)
    draft = publication_draft(
        namespace="ns",
        space="ENG",
        title="Wave Report",
        kind="wave",
        page_id="101",
        expected_parent_id="100",
        base_version="1",
        content=content,
        artifact=stored.ref,
        parent_anchor="anchor-1",
        approved_anchor="anchor-1",
        validate=lambda _: {"errors": 0},
        routes={"wave": "100"},
    )
    outbox = PublicationOutbox(tmp_path / "pub.sqlite")
    action_key = d.ActionKey("pub-1")
    job = outbox.enqueue(draft, action_key)
    outbox.approve(ApprovalSelection(action_key, job.revision, draft.digest), owner)

    class FakePublisher:
        def publish(self, _plan: object, _key: d.ActionKey) -> d.PublicationReceipt:
            return d.PublicationReceipt(draft.target, "2", draft.content_ref.sha256)

        def readback(self, target: d.PublicationTarget) -> d.ReadbackReceipt:
            return d.ReadbackReceipt(target, "2", draft.content_ref.sha256, True)

    kg = SQLiteKnowledgeStore(tmp_path / "kg.sqlite")
    reg = RegistryJournal(tmp_path / "registry.sqlite")
    mem_file = tmp_path / "current.md"
    mem_file.write_text("# Active status\n", encoding="utf-8")
    init_mem_sha = sha256(mem_file.read_bytes()).hexdigest()
    mirror_buf: dict[str, bytes] = {}

    coord = PublicationBundleCoordinator(tmp_path / "bundles.sqlite", outbox, artifacts, kg, owner)
    status = coord.settle(
        action_key,
        study_id="study-1",
        publisher=FakePublisher(),
        mirrors=[(lambda b: mirror_buf.__setitem__("m1", b), lambda: mirror_buf.get("m1", b""))],
        mirror_ids=["mirror-1"],
        attachments={
            "fig.png": {
                "mime": "image/png",
                "size": 4,
                "sha256": sha256(b"PNG!").hexdigest(),
                "local_validation_ref": "ok",
            },
        },
        read_attachment=lambda _: ("image/png", b"PNG!"),
        registry_journal=reg,
        registry_bundle={
            "parent": "",
            "cycle_id": cid,
            "archive_ref": "ev-1",
            "source_manifest_ref": "ev-1",
            "events": [{
                "id": "B-1",
                "registry": "bugs",
                "state": "DETECTED",
                "revision": 1,
                "scope": "core",
                "reason": "Found edge case",
                "evidence": ["ev-1"],
            }],
        },
        verify_ref=lambda r: r == "ev-1",
        memory_path=mem_file,
        memory_block="Latest wave settled cleanly.",
        expected_memory_digest=init_mem_sha,
    )
    assert status.completed is True
    assert mirror_buf["m1"] == content
    assert "Latest wave settled cleanly." in mem_file.read_text(encoding="utf-8")
    with pytest.raises(RegistryConflict):
        update_memory(mem_file, "Stale write", expected_digest=init_mem_sha)
    assert sync_mirrors([(lambda b: None, lambda: content)], content) == sha256(content).hexdigest()
    assert verify_attachments({}, lambda _: ("", b""))
