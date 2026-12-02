"""CPU-only wave validation and scheduler transport fault injection."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import hmac
from threading import Event

import pytest

from looplab.core.jsonutil import canonical_json_digest
from looplab.harness.rulepacks import RulepackValidationError, validate_wave_manifest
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


@pytest.mark.parametrize("env", [
    {"CUDA_VISIBLE_DEVICES": "GPU-local-lease"},
    {"LOOPLAB_GROUP_A_GPU_UUIDS": "GPU-local-lease"},
])
def test_scheduler_submit_refuses_local_gpu_lease_before_transport(tmp_path, env):
    transport = SchedulerSimulator()
    backend = SlurmBackend(transport, tmp_path / "intents.sqlite", scheduler_scope="fixture")
    with pytest.raises(ValueError, match="GPU|environment"):
        backend.submit(KEY, {"env": env})
    assert transport.allocations == []
    assert backend.reconcile(KEY) == ClusterStatus("UNKNOWN")
