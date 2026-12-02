"""CPU-only wave validation and scheduler transport fault injection."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import hmac
import subprocess
from threading import Event

import pytest

from looplab.core.jsonutil import canonical_json_digest
from looplab.events.eventstore import EventStore
from looplab.events.invalidation import node_evidence, revoke_evidence
from looplab.events.run_generation import run_generation_token
from looplab.harness.rulepacks import (
    RulepackValidationError,
    project_cpu_panel_receipts,
    record_cpu_panel_receipt,
    validate_wave_manifest,
)
from looplab.runtime.cluster import (
    ClusterBackend,
    ClusterStatus,
    KubernetesBackend,
    SchedulerObservation,
    SlurmBackend,
)


SNAPSHOT = "a" * 64
KEY = "run:n1:g2:a0"
PAYLOAD = {"input": "fixture"}


def wave():
    participants = [
        dict(principal_id=principal, session_id=f"session-{principal}", role=role,
             model_family=family, snapshot_sha256=SNAPSHOT, cuda_visible_devices="",
             gpu_requested=False, live_workspace_mutated=False, meter_truncated=False)
        for principal, role, family in [
            ("audit-a", "auditor", "family-a"),
            ("audit-b", "auditor", "family-b"),
            ("arbiter", "arbiter", "family-c"),
        ]
    ]
    return dict(version=1, snapshot_sha256=SNAPSHOT, participants=participants,
                min_model_families=2,
                contradictions=[dict(contradiction_id="c1", auditor_ids=["audit-a", "audit-b"])],
                resolutions=[dict(contradiction_id="c1", arbiter_id="arbiter",
                                  decision="Retain the reproduced finding", evidence_refs=["log:12"])])


@pytest.mark.parametrize(("field", "value"), [
    ("principal_id", "arbiter"),
    ("session_id", "session-audit-b"),
    ("snapshot_sha256", "b" * 64),
    ("cuda_visible_devices", "-1"),
    ("gpu_requested", True),
    ("gpu_requested", 0),
    ("live_workspace_mutated", True),
    ("meter_truncated", True),
    ("model_family", "FAMILY-B"),
    ("model_family", ""),
])
def test_wave_refuses_conflicting_participant_evidence(field, value):
    manifest = wave()
    manifest["participants"][0][field] = value
    with pytest.raises(RulepackValidationError):
        validate_wave_manifest(manifest, expected_snapshot_sha256=SNAPSHOT)


@pytest.mark.parametrize("change", [
    lambda m: m["resolutions"].clear(),
    lambda m: m["resolutions"].append(m["resolutions"][0]),
    lambda m: m["resolutions"][0].update(arbiter_id="audit-a"),
    lambda m: m["resolutions"][0].update(evidence_refs=[" "]),
    lambda m: m["resolutions"][0].update(contradiction_id="undeclared"),
    lambda m: m["contradictions"][0].update(auditor_ids=["audit-a", "audit-a"]),
    lambda m: m["contradictions"][0].update(auditor_ids=["audit-a", "arbiter"]),
])
def test_wave_requires_exact_evidenced_arbiter_coverage(change):
    manifest = wave()
    change(manifest)
    with pytest.raises(RulepackValidationError):
        validate_wave_manifest(manifest, expected_snapshot_sha256=SNAPSHOT)


def test_wave_signatures_bind_every_participant_to_all_resolutions():
    manifest = wave()
    manifest_sha256 = canonical_json_digest(manifest)
    assert validate_wave_manifest(manifest, expected_snapshot_sha256=SNAPSHOT) == {
        "manifest_sha256": manifest_sha256, "signatures_verified": False,
    }
    keys = {p["principal_id"]: p["principal_id"].encode() for p in manifest["participants"]}
    manifest["signatures"] = {
        principal: hmac.new(secret, manifest_sha256.encode(), hashlib.sha256).hexdigest()
        for principal, secret in keys.items()
    }
    assert validate_wave_manifest(manifest, expected_snapshot_sha256=SNAPSHOT, trusted_keys=keys) == {
        "manifest_sha256": manifest_sha256, "signatures_verified": True,
    }
    with pytest.raises(RulepackValidationError, match="signature"):
        validate_wave_manifest(manifest, expected_snapshot_sha256=SNAPSHOT, trusted_keys={})
    with pytest.raises(RulepackValidationError, match="snapshot"):
        validate_wave_manifest(manifest, expected_snapshot_sha256="b" * 64, trusted_keys=keys)
    manifest["resolutions"][0]["decision"] = "Discard finding"
    with pytest.raises(RulepackValidationError, match="signature"):
        validate_wave_manifest(manifest, expected_snapshot_sha256=SNAPSHOT, trusted_keys=keys)


class SchedulerSimulator:
    def __init__(self, *, remote_id="123", gang=True, lose_reply=False):
        self.remote_id = remote_id
        self.gang = gang
        self.lose_reply = lose_reply
        self.read_unavailable = False
        self.allocations = []
        self.cancellations = []
        self.observation = None
        self.submit_entered = Event()
        self.release_submit = Event()
        self.release_submit.set()

    def gang_available(self):
        return self.gang

    def submit(self, invocation_key, payload, *, expected_ranks, require_gang):
        assert self.gang or not require_gang
        self.allocations.append((invocation_key, payload, expected_ranks, require_gang))
        self.submit_entered.set()
        if not self.release_submit.wait(5):
            raise TimeoutError("simulator submission stalled")
        self.observation = SchedulerObservation(
            invocation_key, self.remote_id, "PENDING", gang_controller=self.gang,
        )
        if self.lose_reply:
            raise TimeoutError("lost submit response")
        return self.observation

    def observe(self, invocation_key, remote_id):
        if self.read_unavailable:
            raise ConnectionError("scheduler evidence unavailable")
        return self.observation

    def cancel(self, invocation_key, remote_id):
        self.cancellations.append((invocation_key, remote_id))
        if (self.observation is None or self.observation.invocation_key != invocation_key
                or self.observation.remote_id != remote_id):
            raise OSError("identity precondition rejected")
        self.observation = replace(self.observation, state="CANCELLED")


@pytest.mark.parametrize(("backend_type", "remote_id", "running", "done"), [
    (SlurmBackend, "123", "RUNNING", "COMPLETED"),
    (KubernetesBackend, "uid-123", "RUNNING", "SUCCEEDED"),
])
def test_lost_submit_restart_and_failed_reconcile_preserve_one_allocation(
        tmp_path, backend_type, remote_id, running, done):
    transport = SchedulerSimulator(remote_id=remote_id, lose_reply=True)
    journal = tmp_path / "intents.sqlite"
    backend: ClusterBackend = backend_type(transport, journal, scheduler_scope="fixture")
    assert backend.submit(KEY, PAYLOAD, expected_ranks=2) == ClusterStatus("UNKNOWN")
    backend = backend_type(transport, journal, scheduler_scope="fixture")
    transport.read_unavailable = True
    assert backend.submit(KEY, PAYLOAD, expected_ranks=2) == ClusterStatus("UNKNOWN")
    assert backend.submit(KEY, {"input": "changed"}, expected_ranks=2) == ClusterStatus("REFUSED")
    assert backend.submit(KEY, PAYLOAD, expected_ranks=1) == ClusterStatus("REFUSED")
    moved = backend_type(transport, journal, scheduler_scope="other")
    assert moved.submit(KEY, PAYLOAD, expected_ranks=2) == ClusterStatus("REFUSED")
    transport.read_unavailable = False
    transport.observation = replace(transport.observation, state=running,
                                    admitted_ranks=frozenset({0, 1}))
    assert backend.reconcile(KEY) == ClusterStatus("RUNNING", remote_id)
    transport.observation = replace(transport.observation, state=done)
    assert backend.reconcile(KEY) == ClusterStatus("SUCCEEDED", remote_id)
    assert len(transport.allocations) == 1


def test_slurm_concurrent_submit_and_cancel_use_original_job(tmp_path):
    transport = SchedulerSimulator()
    transport.release_submit.clear()
    journal = tmp_path / "intents.sqlite"
    one = SlurmBackend(transport, journal, scheduler_scope="fixture")
    two = SlurmBackend(transport, journal, scheduler_scope="fixture")
    with ThreadPoolExecutor() as pool:
        future = pool.submit(one.submit, KEY, PAYLOAD)
        try:
            assert transport.submit_entered.wait(5)
            assert two.submit(KEY, PAYLOAD) == ClusterStatus("UNKNOWN")
        finally:
            transport.release_submit.set()
        assert future.result() == ClusterStatus("PENDING", "123")
    assert two.cancel(KEY) == ClusterStatus("CANCELLED", "123")
    assert one.submit(KEY, PAYLOAD) == ClusterStatus("CANCELLED", "123")
    assert len(transport.allocations) == 1
    assert transport.cancellations == [(KEY, "123")]


def test_slurm_does_not_accept_job_steps_or_rebinding(tmp_path):
    transport = SchedulerSimulator(remote_id="123.batch")
    backend = SlurmBackend(transport, tmp_path / "intents.sqlite", scheduler_scope="fixture")
    assert backend.submit(KEY, PAYLOAD) == ClusterStatus("UNKNOWN")
    transport.observation = replace(transport.observation, remote_id="123", invocation_key="other")
    assert backend.reconcile(KEY) == ClusterStatus("UNKNOWN")
    transport.observation = replace(transport.observation, invocation_key=KEY)
    assert backend.reconcile(KEY) == ClusterStatus("PENDING", "123")
    transport.observation = replace(transport.observation, remote_id="124", state="COMPLETED")
    assert backend.reconcile(KEY) == ClusterStatus("UNKNOWN", "123")
    assert len(transport.allocations) == 1


def test_kubernetes_missing_gang_controller_allocates_nothing(tmp_path):
    transport = SchedulerSimulator(remote_id="uid-123", gang=False)
    backend = KubernetesBackend(transport, tmp_path / "intents.sqlite", scheduler_scope="fixture")
    assert backend.capabilities().requires_gang is True
    assert backend.submit(KEY, PAYLOAD, expected_ranks=2) == ClusterStatus("REFUSED")
    assert backend.reconcile(KEY) == ClusterStatus("REFUSED")
    transport.gang = True
    assert backend.submit(KEY, PAYLOAD, expected_ranks=2) == ClusterStatus("REFUSED")
    assert transport.allocations == []


def test_kubernetes_requires_exact_gang_and_rejects_replaced_uid(tmp_path):
    transport = SchedulerSimulator(remote_id="uid-123")
    backend = KubernetesBackend(transport, tmp_path / "intents.sqlite", scheduler_scope="fixture")
    assert backend.submit(KEY, PAYLOAD, expected_ranks=2) == ClusterStatus("PENDING", "uid-123")
    assert transport.allocations == [(KEY, PAYLOAD, 2, True)]
    partial = replace(transport.observation, admitted_ranks=frozenset({0}))
    transport.observation = partial
    assert backend.reconcile(KEY) == ClusterStatus("PENDING", "uid-123")
    transport.observation = replace(partial, gang_stalled=True)
    assert backend.submit(KEY, PAYLOAD, expected_ranks=2) == ClusterStatus("UNKNOWN", "uid-123")
    transport.observation = replace(partial, state="RUNNING")
    assert backend.reconcile(KEY) == ClusterStatus("UNKNOWN", "uid-123")
    full = replace(partial, state="RUNNING", admitted_ranks=frozenset({0, 1}))
    transport.observation = replace(full, gang_controller=False)
    assert backend.reconcile(KEY) == ClusterStatus("UNKNOWN", "uid-123")
    transport.observation = full
    assert backend.reconcile(KEY) == ClusterStatus("RUNNING", "uid-123")
    transport.observation = replace(full, remote_id="replacement")
    assert backend.cancel(KEY) == ClusterStatus("UNKNOWN", "uid-123")
    assert transport.cancellations == [(KEY, "uid-123")]
    assert transport.observation.state == "RUNNING"
    assert len(transport.allocations) == 1


@pytest.mark.parametrize("payload", [
    {"env": {"CUDA_VISIBLE_DEVICES": "GPU-local-lease"}},
    {"env": {"NVIDIA_VISIBLE_DEVICES": "GPU-local-lease"}},
    {"env": {"ROCR_VISIBLE_DEVICES": "0"}},
    {"env": {"LOOPLAB_GROUP_A_GPU_UUIDS": "GPU-local-lease"}},
    {"spec": {"containers": [{"env": [{"name": "CUDA_VISIBLE_DEVICES", "value": "0"}]}]}},
    {"spec": {"containers": [{"env": [{"name": "NVIDIA_VISIBLE_DEVICES", "valueFrom": {"fieldRef": {}}}]}]}},
    {"job": {"environment": {"LOOPLAB_GROUP_A_GPU_UUIDS": "GPU-0"}}},
    {"gpu_lease": "GPU-local-lease"},
    {"bad": float("nan")},
])
def test_scheduler_submit_refuses_local_gpu_lease_before_transport(tmp_path, payload):
    transport = SchedulerSimulator()
    backend = SlurmBackend(transport, tmp_path / "intents.sqlite", scheduler_scope="fixture")
    with pytest.raises(ValueError, match="GPU|environment|canonical"):
        backend.submit(KEY, payload)
    assert transport.allocations == []
    assert backend.reconcile(KEY) == ClusterStatus("UNKNOWN")


def test_wave_fail_closed_on_malformed_unsigned_signatures_and_model_family():
    for bad_sigs in ("corrupt", {"arbiter": "a" * 64},
                     {"audit-a": "z" * 64, "audit-b": "a" * 64, "arbiter": "a" * 64}):
        manifest = wave()
        manifest["signatures"] = bad_sigs
        with pytest.raises(RulepackValidationError, match="signature"):
            validate_wave_manifest(manifest, expected_snapshot_sha256=SNAPSHOT)

    no_min = wave()
    del no_min["min_model_families"]
    no_min["participants"][0]["model_family"] = ""
    with pytest.raises(RulepackValidationError, match="model_family"):
        validate_wave_manifest(no_min, expected_snapshot_sha256=SNAPSHOT)

    arb_bad = wave()
    arb_bad["participants"][2]["model_family"] = 123
    with pytest.raises(RulepackValidationError, match="model_family"):
        validate_wave_manifest(arb_bad, expected_snapshot_sha256=SNAPSHOT)

    nan_manifest = wave()
    nan_manifest["extra"] = float("nan")
    with pytest.raises(RulepackValidationError, match="canonical"):
        validate_wave_manifest(nan_manifest, expected_snapshot_sha256=SNAPSHOT)


def test_record_cpu_panel_receipt_binds_verified_wave_manifest(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    store = EventStore(run_dir / "events.jsonl")
    store.append("run_started", {"direction": "max", "run_id": "wave-panel", "run_uid": "uid-wave-1"})
    store.append("node_created", {"node_id": 0, "idea": {"operator": "draft"},
                                  "code": "", "files": {}, "operator": "draft", "parent_ids": []})
    store.append("node_evaluated", {"node_id": 0, "metric": 0.42})
    gen = run_generation_token(store.read_all())
    ev = node_evidence(0, 0)
    rulepack = {
        "version": 1,
        "rulepack_id": "wave-pack",
        "rulepack_version": "1.0.0",
        "report_rules": {"max_body_bytes": 16384},
    }
    manifest = wave()
    manifest["resolutions"][0]["evidence_refs"] = [ev]
    digest = canonical_json_digest(manifest)
    keys = {p["principal_id"]: p["principal_id"].encode() for p in manifest["participants"]}
    manifest["signatures"] = {
        principal: hmac.new(secret, digest.encode(), hashlib.sha256).hexdigest()
        for principal, secret in keys.items()
    }
    findings = [
        {"auditor_id": "audit-a", "role": "cpu_auditor", "finding": "Check slice calibration"},
        {"auditor_id": "audit-b", "role": "cpu_auditor", "finding": "Verify rank determinism"},
    ]
    verdict = {"arbiter_id": "arbiter", "summary": "Retain reproduced finding"}

    with pytest.raises(RulepackValidationError, match="wave_manifest"):
        record_cpu_panel_receipt(
            run_dir,
            panel_id="wave-mismatch",
            rulepack=rulepack,
            expected_generation=gen,
            auditor_findings=[findings[0]],
            arbiter_verdict=verdict,
            evidence_refs=[ev],
            wave_manifest=manifest,
            expected_snapshot_sha256=SNAPSHOT,
            trusted_wave_keys=keys,
        )

    receipt = record_cpu_panel_receipt(
        run_dir,
        panel_id="wave-bound",
        rulepack=rulepack,
        expected_generation=gen,
        auditor_findings=findings,
        arbiter_verdict=verdict,
        evidence_refs=[ev],
        wave_manifest=manifest,
        expected_snapshot_sha256=SNAPSHOT,
        trusted_wave_keys=keys,
    )
    assert receipt["wave_manifest_sha256"] == digest
    assert receipt["wave_signatures_verified"] is True
    assert project_cpu_panel_receipts(run_dir)[0]["status"] == "CURRENT"

    revoke_evidence(store, ev, "withdrawn control")
    assert project_cpu_panel_receipts(run_dir)[0]["status"] == "STALE"


def test_scheduler_subprocess_errors_and_invalid_keys_fail_safe(tmp_path):
    class SubprocessFailingTransport(SchedulerSimulator):
        def __init__(self):
            super().__init__(remote_id="777")
            self.fail_submit = True
            self.fail_observe = False
            self.fail_cancel = True

        def submit(self, invocation_key, payload, *, expected_ranks, require_gang):
            self.allocations.append((invocation_key, payload, expected_ranks, require_gang))
            self.observation = SchedulerObservation(
                invocation_key, self.remote_id, "RUNNING", gang_controller=True,
                admitted_ranks=frozenset(range(expected_ranks)),
            )
            if self.fail_submit:
                raise subprocess.TimeoutExpired(cmd=["sbatch"], timeout=5.0)
            return self.observation

        def observe(self, invocation_key, remote_id):
            if self.fail_observe:
                raise subprocess.CalledProcessError(1, ["sacct"])
            return self.observation

        def cancel(self, invocation_key, remote_id):
            self.cancellations.append((invocation_key, remote_id))
            if self.fail_cancel:
                raise subprocess.TimeoutExpired(cmd=["scancel"], timeout=5.0)
            self.observation = replace(self.observation, state="CANCELLED")

    transport = SubprocessFailingTransport()
    backend = SlurmBackend(transport, tmp_path / "intents.sqlite", scheduler_scope="fixture")
    for bad_key in ("", "   ", None):
        with pytest.raises(ValueError, match="invocation key"):
            backend.reconcile(bad_key)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="invocation key"):
            backend.cancel(bad_key)  # type: ignore[arg-type]

    assert backend.submit(KEY, PAYLOAD) == ClusterStatus("UNKNOWN")
    transport.fail_observe = True
    assert backend.reconcile(KEY) == ClusterStatus("UNKNOWN")
    assert backend.submit(KEY, PAYLOAD) == ClusterStatus("UNKNOWN")
    transport.fail_observe = False
    assert backend.reconcile(KEY) == ClusterStatus("RUNNING", "777")
    assert backend.cancel(KEY) == ClusterStatus("UNKNOWN", "777")
    transport.fail_cancel = False
    assert backend.cancel(KEY) == ClusterStatus("CANCELLED", "777")
    assert len(transport.allocations) == 1
