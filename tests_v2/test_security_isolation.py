"""Exercise the authentication boundary, physical admission, and one-shot vault."""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import fields, replace
from errno import EACCES, EPERM
from hashlib import sha256
import os
from pathlib import Path
from queue import SimpleQueue
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
from threading import Event, Thread
from types import SimpleNamespace
from typing import Protocol

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from looplab_v2.adapters.isolation import (
    L0CooperativeBoundary, L1SealedBoundary, L1SupervisedBoundary, L2BlindVaultBoundary, L2ContainerBoundary,
    L2HostBoundary,
)
from looplab_v2.adapters.isolation.blind_vault import (
    BlindVaultClient, BlindVaultService, LockboxLedger, LockboxManifest, SCORE_CAPABILITY,
    TicketState, VAULT_AUDIENCE, VaultSocketTransport, VaultTLSServer, VaultUnixServer,
    _VaultHandler, encode_predictions, verify_score_receipt,
)
from looplab_v2.adapters.isolation.owner_auth import PrincipalAuthenticator, PrincipalKind
from looplab_v2.adapters.isolation.profiles import (
    BoundaryEvidence, CapabilityVector, OperatorKeyUnsealer, ProfileIsolationProvider,
    PublicKeySealer, SealingError,
)
from looplab_v2.protocol import commands as c, dto as d
from looplab_v2.protocol.errors import ErrorCode as E, ProtocolError


@pytest.fixture
def auth() -> PrincipalAuthenticator:
    return PrincipalAuthenticator(owner_key=b"owner-key" * 4, worker_key=b"worker-key" * 4,
                                  unix_owners={(os.getuid(), "ns"): "operator"})


def _authorization(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_authenticated_owner_amends_through_active_driver_and_worker_claim(
    lab: SimpleNamespace, auth: PrincipalAuthenticator,
) -> None:
    owner_token = auth.issue_owner("operator", "ns")
    owner = auth.authenticate_request(_authorization(owner_token), {}, namespace="ns")
    worker = auth.verify_token(auth.issue_worker("executor", "ns", ("drive", "claim", "ack")))
    assert owner.kind is PrincipalKind.OWNER
    assert worker.kind is PrincipalKind.WORKER
    scoring = d.EvalContract("eval", "closure-original", "dev", "mae", direction="min")
    protocol = c.ProtocolSpec(eval_contracts=(scoring,))
    started = lab.service.start(c.StartCommand(create_spec=c.CreateStudySpec("study", "task"),
                                              domain="regression", protocol=protocol), owner.access)
    assert started.http_status == 200
    taken = lab.service.start(c.StartCommand(study_id="study", takeover=True), worker.access)
    lease = taken.response["driver"]
    envelope = d.TaskEnvelope("ob", "inputs", 1, "accept/v1", {})
    lab.authority.add_obligation(d.Obligation("ob", "ns", "study", "review", envelope))
    claim = lab.service.next(c.NextCommand("study", claim=True), worker.access).response["claim"]
    stage = d.StageSpec("score", "score", evaluator_ref="contract:eval")
    attempt = c.ExperimentPayload("experiment", "attempt", "arm", "eval", "source", "config", (stage,))
    assert lab.service.submit(c.SubmitExperiment("study", attempt, driver_term=lease.driver_term),
                              worker.access).http_status == 200
    edit = c.SubmitAmend("study", c.AmendPayload("Raise budget", replace(protocol, usd_cap=1)),
                         protocol_rev=1, driver_term=1, idempotency_key="budget")
    amended = lab.service.submit(edit, owner.access)
    assert amended.http_status == 200
    assert lab.service.submit(edit, owner.access) == amended
    snapshot = lab.service.status(c.StatusCommand("study", "full"), owner.access)
    prior, active = snapshot.revisions
    assert snapshot.studies[0].protocol_rev == active.protocol_rev == 2
    assert snapshot.studies[0].driver_term == lease.driver_term
    assert snapshot.obligations[0].claim == claim
    assert snapshot.attempts[0].protocol_rev == prior.protocol_rev == 1
    assert active.measurement_digest == prior.measurement_digest
    assert active.admission_digest != prior.admission_digest
    events = [event for event in lab.authority.journal if event.event_type == "protocol_amended"]
    assert len(events) == 1 and events[0].actor_principal == owner.access.principal_id

    changed = replace(protocol, usd_cap=1, eval_contracts=(replace(scoring, closure_sha256="closure-next"),))
    revised = lab.service.submit(c.SubmitAmend("study", c.AmendPayload("Update scorer", changed),
                                              protocol_rev=2), owner.access).response["protocol"]
    assert revised.protocol_rev == 3
    assert revised.admission_digest == active.admission_digest
    assert revised.measurement_digest != active.measurement_digest
    preset = lab.service.submit(c.SubmitAmend(
        "study", c.AmendPayload("Switch execution preset", preset="heavy-gpu-ddp"), protocol_rev=3,
        driver_term=1,
    ), owner.access)
    assert preset.http_status == 200 and preset.response["protocol"].protocol_rev == 4
    upgraded = lab.service.status(c.StatusCommand("study", "full"), owner.access)
    assert upgraded.studies[0].preset_id == "heavy-gpu-ddp"
    assert upgraded.studies[0].driver_term == lease.driver_term


def test_worker_cannot_assert_owner_in_body_headers_or_token(
    lab: SimpleNamespace, auth: PrincipalAuthenticator,
) -> None:
    token = auth.issue_worker("operator", "ns", ("drive",))
    headers = _authorization(token)
    for incoming_headers, body in ((headers, {"role": "owner"}),
                                    ({**headers, "X-LoopLab-Principal-Kind": "owner"}, {}),
                                    ({**headers, "X-Owner": "true"}, {})):
        with pytest.raises(ProtocolError) as forged:
            auth.authenticate_request(incoming_headers, body, namespace="ns")
        assert forged.value.http_status == 403
    with pytest.raises(ProtocolError) as denied:
        lab.service.dispatch("submit", {"kind": "amend", "study_id": "study", "payload": {"reason": "edit"}},
                             auth.authenticate_request(headers, {}, namespace="ns").access)
    assert denied.value.http_status == 403
    with pytest.raises(ProtocolError) as forged_token:
        auth.verify_token(token.replace("ll-worker-v1.", "ll-owner-v1.", 1))
    assert forged_token.value.http_status == 401
    with pytest.raises(ProtocolError) as namespace:
        auth.verify_token(token, namespace="other")
    assert namespace.value.http_status == 403
    with pytest.raises(ProtocolError) as unchecked_capability:
        auth.issue_worker("operator", "ns", ("create_study",))
    assert unchecked_capability.value.http_status == 403
    with pytest.raises(ProtocolError) as unchecked_amend:
        auth.issue_worker("operator", "ns", ("amend",))
    assert unchecked_amend.value.http_status == 403
    assert auth.verify_token(token).access.principal_id != auth.verify_token(
        auth.issue_owner("operator", "ns")).access.principal_id


def test_unix_owner_uses_kernel_peer_credentials_and_explicit_bearer_takes_precedence(
    auth: PrincipalAuthenticator,
) -> None:
    left, right = socket.socketpair()
    with left, right:
        owner = auth.authenticate_request({}, {}, namespace="ns", unix_connection=left)
        assert owner.kind is PrincipalKind.OWNER
        assert owner.access.principal_id == "owner:operator"
        worker = auth.issue_worker("executor", "ns", ("read",))
        assert auth.authenticate_request(_authorization(worker), {}, namespace="ns", unix_connection=left).kind is (
            PrincipalKind.WORKER
        )
        with pytest.raises(ProtocolError) as wrong_namespace:
            auth.authenticate_unix(left, "other")
        assert wrong_namespace.value.http_status == 401


def test_worker_token_expires_at_credential_authority_clock() -> None:
    now = [1000.0]
    auth = PrincipalAuthenticator(worker_key=b"k" * 32, clock=lambda: now[0])
    token = auth.issue_worker("runner", "ns", ("claim:wave",), ttl_s=2)
    now[0] += 1.99
    assert auth.verify_token(token).access.capabilities == ("claim:wave",)
    now[0] += 0.01
    with pytest.raises(ProtocolError) as expired:
        auth.verify_token(token)
    assert expired.value.code == E.UNAUTHENTICATED


class ProbedBackend:
    def __init__(self, vector: CapabilityVector) -> None:
        self.vector = vector
        self.active: set[d.BoundaryRef] = set()

    def probe(self, request: d.IsolationRequest) -> BoundaryEvidence:
        return BoundaryEvidence(self.vector, "host-probe")

    def prepare(self, plan: d.BoundaryPlan, boundary: d.BoundaryRef) -> None:
        self.active.add(boundary)

    def attest(self, plan: d.BoundaryPlan, boundary: d.BoundaryRef, nonce: str) -> BoundaryEvidence | None:
        if boundary in self.active:
            return BoundaryEvidence(self.vector, f"prepared-boundary:{nonce}")
        return None

    def destroy(self, plan: d.BoundaryPlan, boundary: d.BoundaryRef) -> str:
        self.active.discard(boundary)
        return "teardown-observed"


def test_default_provider_refuses_strong_profiles_at_isolated_start(
    lab: SimpleNamespace, auth: PrincipalAuthenticator,
) -> None:
    provider = ProfileIsolationProvider()
    lab.service.isolation = provider
    owner = auth.verify_token(auth.issue_owner("operator", "ns")).access
    for contour in d.IsolationContour:
        assert provider.probe(d.IsolationRequest(contour)).contours == (
            (d.IsolationContour.L0,) if contour == d.IsolationContour.L0 else ()
        )
        receipt = lab.service.start(c.StartCommand(
            create_spec=c.CreateStudySpec(f"study-{contour}", "task"), domain="data", mode="isolated",
            protocol=c.ProtocolSpec(isolation_minimum=contour),
        ), owner)
        assert receipt.http_status == 412 and receipt.error.code == E.ISOLATION_UNENFORCEABLE
    assert not lab.authority.get_snapshot(d.AuthorityQuery("ns")).studies


@pytest.mark.parametrize("missing", [
    "label_confidentiality", "scorer_integrity", "journal_integrity", "process_containment",
    "device_exclusivity", "network_containment", "credential_isolation", "durability",
])
def test_required_negative_probe_fails_closed_even_after_preparation(missing: str) -> None:
    names = {field.name for field in fields(CapabilityVector)}
    assert len(names) == 8
    full = CapabilityVector(**dict.fromkeys(names, True))
    backend = ProbedBackend(replace(full, **{missing: False}))
    contour = d.IsolationContour.L2_CONTAINER
    provider = ProfileIsolationProvider({contour: backend})
    request = d.IsolationRequest(contour, (missing,), d.ResourceSpec(accelerator_count=1))
    plan = d.BoundaryPlan(request, "stage", d.ExecutionFence("store", 1), {missing: True})
    key = d.ActionKey("allocate")
    assert missing not in provider.probe(request).capabilities
    with pytest.raises(ProtocolError) as failure:
        provider.prepare(plan, key)
    assert failure.value.http_status == 412
    assert backend.active == set()

    backend.vector = full
    boundary = provider.prepare(plan, key)
    assert provider.prepare(plan, key) == boundary
    backend.vector = replace(full, **{missing: False})
    with pytest.raises(ProtocolError) as lost:
        provider.attest(boundary.ref, boundary.nonce)
    assert lost.value.http_status == 412
    backend.vector = full
    with pytest.raises(ProtocolError) as mismatched:
        provider.attest(boundary.ref, "foreign-nonce")
    assert mismatched.value.http_status == 412
    attestation = provider.attest(boundary.ref, boundary.nonce)
    assert attestation.nonce == boundary.nonce and attestation.evidence_ref
    assert all(getattr(attestation, name) for name in names)
    assert provider.destroy(boundary.ref, plan.fence).destroyed
    assert provider.destroy(boundary.ref, plan.fence).destroyed
    with pytest.raises(ProtocolError) as stale:
        provider.destroy(boundary.ref, d.ExecutionFence("old", 1))
    assert stale.value.code == E.EXECUTION_UNKNOWN
    with pytest.raises(ProtocolError) as destroyed:
        provider.attest(boundary.ref, boundary.nonce)
    assert destroyed.value.http_status == 412


def test_sealed_and_blind_profiles_keep_device_claim_independent() -> None:
    base = CapabilityVector(label_confidentiality=True, process_containment=True)
    vault = replace(base, scorer_integrity=True, journal_integrity=True, credential_isolation=True, durability=True)
    l1 = d.IsolationContour.L1
    sealed = d.IsolationContour.L1_SEALED
    blind = d.IsolationContour.L2_BLIND_VAULT
    provider = ProfileIsolationProvider({
        l1: ProbedBackend(base), sealed: ProbedBackend(base), blind: ProbedBackend(vault),
    })
    assert "label_confidentiality" not in provider.require_launch(d.IsolationRequest(l1)).capabilities
    assert "label_confidentiality" in provider.require_launch(d.IsolationRequest(sealed)).capabilities
    assert blind in provider.require_launch(d.IsolationRequest(blind)).contours
    with pytest.raises(ProtocolError) as unavailable:
        provider.require_launch(d.IsolationRequest(blind, resources=d.ResourceSpec(exclusive=True)))
    assert unavailable.value.http_status == 412


def _boundary(
    provider: ProfileIsolationProvider, contour: d.IsolationContour, *,
    resources: d.ResourceSpec | None = None, required: tuple[str, ...] = (),
) -> tuple[d.BoundaryPlan, d.BoundaryReceipt]:
    plan = d.BoundaryPlan(d.IsolationRequest(contour, required, resources or d.ResourceSpec()),
                          "invocation", d.ExecutionFence("store", 1))
    return plan, provider.prepare(plan, d.ActionKey("isolated-stage"))


def test_cooperative_boundary_runs_local_cpu_and_attests_no_security_claims() -> None:
    contour = d.IsolationContour.L0
    provider = ProfileIsolationProvider({contour: L0CooperativeBoundary()})
    plan, receipt = _boundary(provider, contour)
    result = provider.run(receipt.ref, receipt.nonce, ("/bin/sh", "-c", "read word; printf '%s' \"$word\""),
                          input=b"cooperative\n")
    assert result.returncode == 0 and result.stdout == b"cooperative"
    attestation = provider.attest(receipt.ref, receipt.nonce)
    assert not any(getattr(attestation, capability.name) for capability in fields(CapabilityVector))
    assert provider.destroy(receipt.ref, plan.fence).destroyed
    with pytest.raises(ProtocolError) as unavailable:
        provider.require_launch(d.IsolationRequest(contour, ("scorer_integrity",)))
    assert unavailable.value.http_status == 412


def test_supervised_boundary_scrubs_credentials_uses_private_workspace_and_enforces_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    contour = d.IsolationContour.L1
    root = tmp_path / "isolation"
    backend = L1SupervisedBoundary(root=root)
    provider = ProfileIsolationProvider({contour: backend})
    if os.geteuid() == 0:
        with pytest.raises(ProtocolError) as unavailable:
            _boundary(provider, contour)
        assert unavailable.value.http_status == 412
        return
    assert not root.exists()
    assert backend.probe(d.IsolationRequest(contour)) is not None
    assert root.stat().st_mode & 0o777 == 0o700
    assert not tuple(root.iterdir())
    monkeypatch.setenv("LOOPLAB_OWNER_TOKEN", "operator-session-test-secret")
    monkeypatch.setenv("BASH_ENV", str(tmp_path / "operator-profile.sh"))
    (tmp_path / "operator-profile.sh").write_text("exit 82\n")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("operator state")
    plan, receipt = _boundary(provider, contour)
    workspace = backend.workspace(receipt.ref)
    assert workspace.stat().st_mode & 0o777 == 0o700
    result = provider.run(receipt.ref, receipt.nonce, ("/bin/bash", "-s"), input=b"""
set -eu
test "$HOME" = "$PWD"
test "$TMPDIR" = "$PWD"
test -z "${LOOPLAB_OWNER_TOKEN:-}"
test -z "${BASH_ENV:-}"
mkdir -p .git
echo candidate > .git/HEAD
echo ran
""")
    assert result.returncode == 0 and result.stdout == b"ran\n"
    assert (workspace / ".git" / "HEAD").read_text() == "candidate\n"
    assert (tmp_path / ".git" / "HEAD").read_text() == "operator state"
    with pytest.raises(subprocess.TimeoutExpired):
        provider.run(receipt.ref, receipt.nonce, ("/bin/sh", "-c", "sleep 30 & wait"), timeout_s=0.1)
    attestation = provider.attest(receipt.ref, receipt.nonce)
    assert attestation.process_containment and not attestation.credential_isolation
    assert provider.destroy(receipt.ref, plan.fence).destroyed
    assert not workspace.exists()


def test_host_boundary_requires_real_principals_mounts_and_cgroup(tmp_path: Path, lab: SimpleNamespace) -> None:
    contour = d.IsolationContour.L2_HOST
    roots = [tmp_path / name for name in ("authority", "scorer", "labels", "credentials")]
    for path in roots:
        path.mkdir()
    # Existing paths alone cannot prove ownership separation or an enforceable service.
    backend = L2HostBoundary(worker_uid=65534, worker_gid=65534, authority_uid=65001, judge_uid=65002,
                             authority_root=roots[0], scorer_root=roots[1], labels_root=roots[2],
                             credentials_root=roots[3], systemd_run="/bin/false", systemctl="/bin/false")
    provider = ProfileIsolationProvider({contour: backend})
    lab.service.isolation = provider
    receipt = lab.service.start(c.StartCommand(create_spec=c.CreateStudySpec("host", "task"), domain="regression",
                                              mode="isolated", protocol=c.ProtocolSpec(isolation_minimum=contour)),
                                lab.owner)
    assert receipt.http_status == 412 and receipt.error.code == E.ISOLATION_UNENFORCEABLE
    with pytest.raises(ProtocolError) as refused:
        _boundary(provider, contour)
    assert refused.value.http_status == 412
    argv = backend._argv("test.service", ("/bin/true",), 5)
    assert f"--property=ReadOnlyPaths={roots[0]} {roots[1]}" in argv
    assert f"--property=InaccessiblePaths=/run {roots[2]} {roots[3]}" in argv
    assert {"--property=User=65534", "--property=PrivateNetwork=yes", "--property=DevicePolicy=closed",
            "--property=NoNewPrivileges=yes", "--property=TasksMax=128"} <= set(argv)


def test_container_boundary_pins_image_and_refuses_unavailable_daemon(tmp_path: Path, lab: SimpleNamespace) -> None:
    contour = d.IsolationContour.L2_CONTAINER
    address = tmp_path / "missing.sock"
    with pytest.raises(ValueError, match="immutable"):
        L2ContainerBoundary(image="worker:latest", daemon_socket=address)
    image = "worker@sha256:" + "a" * 64
    backend = L2ContainerBoundary(image=image, daemon_socket=address, docker="/bin/false")
    provider = ProfileIsolationProvider({contour: backend})
    lab.service.isolation = provider
    receipt = lab.service.start(c.StartCommand(create_spec=c.CreateStudySpec("oci", "task"), domain="regression",
                                              mode="isolated", protocol=c.ProtocolSpec(isolation_minimum=contour)),
                                lab.owner)
    assert receipt.http_status == 412 and receipt.error.code == E.ISOLATION_UNENFORCEABLE
    with pytest.raises(ProtocolError) as refused:
        _boundary(provider, contour)
    assert refused.value.http_status == 412
    argv = backend._create_argv("runner", ("/bin/sh", "-c", "true"))
    assert argv[-4:] == ("--", image, "-c", "true")
    assert {"--read-only", "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--pull=never", "--user=65534:65534", "--cgroupns=private"} <= set(argv)
    assert all(not option.startswith(("--volume", "--mount", "--device", "--privileged", "--pid=host"))
               for option in argv)


class _OpenSSL(Protocol):
    def __call__(self, *args: str, cwd: Path | None = None) -> bytes: ...


@pytest.fixture
def openssl() -> _OpenSSL:
    binary = shutil.which("openssl", path=os.defpath)
    assert binary is not None

    def run(*args: str, cwd: Path | None = None) -> bytes:
        return subprocess.run([binary, *args], cwd=cwd, check=True, capture_output=True, timeout=20).stdout

    return run


def test_sealing_uses_public_recipient_and_private_key_stays_with_operator(tmp_path: Path, openssl: _OpenSSL) -> None:
    training = tmp_path / "training"
    training.mkdir()
    operator = tmp_path / "operator"
    operator.mkdir()
    private = operator / "key.pem"
    public = training / "recipient.pem"
    openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(private))
    openssl("pkey", "-in", str(private), "-pubout", "-out", str(public))
    sealer = PublicKeySealer(public)
    unsealer = OperatorKeyUnsealer(private)
    plaintext, context = b"sealed labels\x00\xff", b"pinned-holdout"
    ciphertext = sealer.seal(plaintext, context=context)
    assert ciphertext != plaintext and plaintext not in ciphertext
    assert ciphertext != sealer.seal(plaintext, context=context)
    assert unsealer.unseal(ciphertext, context=context) == plaintext
    assert set(training.iterdir()) == {public}
    with pytest.raises(SealingError):
        OperatorKeyUnsealer(public).unseal(ciphertext, context=context)
    with pytest.raises(SealingError):
        unsealer.unseal(ciphertext, context=b"wrong-release")
    with pytest.raises(SealingError):
        unsealer.unseal(ciphertext[:-1] + bytes([ciphertext[-1] ^ 1]), context=context)


def test_sealed_boundary_stages_only_pinned_ciphertext_and_refuses_tampering(tmp_path: Path, openssl: _OpenSSL) -> None:
    operator, worker = tmp_path / "operator", tmp_path / "worker"
    operator.mkdir()
    worker.mkdir()
    private = operator / "private.pem"
    public = worker / "recipient.pem"
    sealed = worker / "labels.sealed"
    openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(private))
    openssl("pkey", "-in", str(private), "-pubout", "-out", str(public))
    plaintext = b"operator's protected labels"
    context = b"dataset:release"
    sealer = PublicKeySealer(public)
    ciphertext = sealer.seal(plaintext, context=context)
    sealed.write_bytes(ciphertext)
    pin = sha256(ciphertext).hexdigest()
    contour = d.IsolationContour.L1_SEALED
    backend = L1SealedBoundary(sealer, sealed, envelope_sha256=pin, root=worker)
    provider = ProfileIsolationProvider({contour: backend})
    if os.geteuid() == 0:
        with pytest.raises(ProtocolError) as unavailable:
            _boundary(provider, contour)
        assert unavailable.value.http_status == 412
        return
    invalid = L1SealedBoundary(PublicKeySealer(private), sealed, envelope_sha256=pin, root=worker)
    with pytest.raises(ProtocolError) as private_recipient:
        _boundary(ProfileIsolationProvider({contour: invalid}), contour)
    assert private_recipient.value.http_status == 412
    plan, receipt = _boundary(provider, contour)
    assert provider.attest(receipt.ref, receipt.nonce).label_confidentiality
    workspace = backend.workspace(receipt.ref)
    assert {path.name for path in workspace.iterdir()} == {backend.labels_name}
    result = provider.run(receipt.ref, receipt.nonce, ("/bin/cat", backend.labels_name))
    assert result.returncode == 0 and result.stdout == ciphertext and plaintext not in result.stdout
    assert OperatorKeyUnsealer(private).unseal(result.stdout, context=context) == plaintext
    with pytest.raises(SealingError):
        OperatorKeyUnsealer(public).unseal(result.stdout, context=context)
    staged = workspace / backend.labels_name
    staged.unlink()
    staged.write_bytes(b"tampered")
    with pytest.raises(ProtocolError) as tampered:
        provider.run(receipt.ref, receipt.nonce, ("/bin/true",))
    assert tampered.value.http_status == 412
    assert provider.destroy(receipt.ref, plan.fence).destroyed


_VaultSetup = tuple[LockboxLedger, LockboxManifest, str, bytes]


@pytest.fixture
def vault_setup(tmp_path: Path, auth: PrincipalAuthenticator) -> _VaultSetup:
    ledger = LockboxLedger(tmp_path / "ledger.sqlite", create=True)
    manifest = LockboxManifest("ns", "study", "release", sha256(b"pinned-release").hexdigest(), 3)
    token = auth.issue_worker("predictor", "ns", (SCORE_CAPABILITY,), audience=VAULT_AUDIENCE, scope="ticket")
    ledger.mint("ticket", manifest, principal_id=auth.verify_token(token, audience=VAULT_AUDIENCE,
                                                                  scope="ticket").access.principal_id)
    signing_key = b"receipt-key" * 4
    return ledger, manifest, token, signing_key


def test_vault_authorizes_exact_workload_and_rejects_replayed_nonce_after_restart(
    auth: PrincipalAuthenticator, vault_setup: _VaultSetup,
) -> None:
    ledger, manifest, token, key = vault_setup
    reads = []

    def labels(pinned: LockboxManifest) -> tuple[float, ...]:
        reads.append(pinned)
        return (1.0, 3.0, 0.0)

    service = BlindVaultService(auth, ledger, labels, signing_key=key)
    data = encode_predictions([1.0, 0.0, 0.0])
    for wrong_token in (auth.issue_owner("operator", "ns"), auth.issue_worker(
        "other-worker", "ns", (SCORE_CAPABILITY,), audience=VAULT_AUDIENCE, scope="ticket",
    ), auth.issue_worker("predictor", "other", (SCORE_CAPABILITY,), audience=VAULT_AUDIENCE, scope="ticket")):
        with pytest.raises(ProtocolError) as denied:
            service.score(wrong_token, "ticket", "a" * 48, data)
        assert denied.value.http_status == 403
    receipt = BlindVaultClient(service).score(token, "ticket", data)
    assert receipt.score == 1.0
    assert verify_score_receipt(key, receipt)
    assert not verify_score_receipt(key, replace(receipt, score=2.0))
    assert not verify_score_receipt(key, replace(receipt, signature="é"))
    assert reads == [manifest]
    restarted = BlindVaultService(auth, LockboxLedger(ledger.path), labels, signing_key=key)
    with pytest.raises(ProtocolError) as replay:
        restarted.score(token, "ticket", receipt.nonce, data)
    assert replay.value.http_status == 403
    assert "nonce" in str(replay.value)
    ledger.retract("ticket")
    with pytest.raises(ProtocolError) as exhausted:
        BlindVaultClient(restarted).score(token, "ticket", data)
    assert exhausted.value.code == E.LOCKBOX_EXHAUSTED
    assert ledger.ticket_state("ticket") == TicketState.SCORED
    assert reads == [manifest]


def test_judge_rejects_code_and_noncanonical_parquet_without_burning(
    auth: PrincipalAuthenticator, vault_setup: _VaultSetup,
) -> None:
    ledger, _, token, key = vault_setup

    def labels(_: LockboxManifest) -> tuple[float, ...]:
        pytest.fail("Invalid predictions caused protected labels to be read")

    table = pa.table({"row_index": [0, 0, 2], "prediction": [1.0, 2.0, 3.0]})
    duplicate_rows = pa.BufferOutputStream()
    pq.write_table(table, duplicate_rows, compression="NONE", store_schema=False, use_dictionary=False)
    code_column = pa.BufferOutputStream()
    pq.write_table(pa.table({"row_index": [0, 1, 2], "prediction": [b"abc", b"def", b"ghi"]}),
                   code_column, compression="NONE", store_schema=False)
    embedded_schema = pa.BufferOutputStream()
    pq.write_table(pa.table({"row_index": [0, 1, 2], "prediction": [1.0, 2.0, 3.0]}),
                   embedded_schema, compression="NONE", use_dictionary=False)
    service = BlindVaultService(auth, ledger, labels, signing_key=key)
    for request in (b"\x80\x04cbuiltins\nprint\n.", b"import os\n", b"PAR1malformedPAR1",
                    duplicate_rows.getvalue().to_pybytes(), code_column.getvalue().to_pybytes(),
                    embedded_schema.getvalue().to_pybytes(),
                    encode_predictions([1.0])):
        with pytest.raises(ProtocolError) as invalid:
            BlindVaultClient(service).score(token, "ticket", request)
        assert invalid.value.http_status == 400
        assert ledger.ticket_state("ticket") == TicketState.MINTED


def test_pre_read_burn_survives_process_exit_over_socket_and_release_alias(
    auth: PrincipalAuthenticator, vault_setup: _VaultSetup, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger, manifest, token, key = vault_setup

    child_script = """
import os
import socket
import sys
from types import SimpleNamespace
from looplab_v2.adapters.isolation.blind_vault import BlindVaultService, LockboxLedger, TicketState, _VaultHandler
from looplab_v2.adapters.isolation.owner_auth import PrincipalAuthenticator

ledger = LockboxLedger(sys.argv[1])
def crash_before_read(manifest):
    assert manifest.release_id == "release"
    assert LockboxLedger(ledger.path).ticket_state("ticket") == TicketState.PRE_READ_BURNED
    os._exit(73)

auth = PrincipalAuthenticator(worker_key=b"worker-key" * 4)
vault = BlindVaultService(auth, ledger, crash_before_read, signing_key=b"receipt-key" * 4)
with socket.socket(fileno=int(sys.argv[2])) as connection:
    connection.settimeout(5)
    _VaultHandler(connection, "local", SimpleNamespace(vault=vault))
"""

    data = encode_predictions([0.0, 0.0, 0.0])
    server, client = socket.socketpair()
    with server, client:
        process = subprocess.Popen((sys.executable, "-c", child_script, str(ledger.path), str(server.fileno())),
                                   pass_fds=(server.fileno(),))
        server.close()

        @contextmanager
        def connect(_transport: VaultSocketTransport) -> Iterator[socket.socket]:
            client.settimeout(5)
            yield client

        monkeypatch.setattr(VaultSocketTransport, "_connect", connect)
        try:
            with pytest.raises(ProtocolError) as lost:
                BlindVaultClient(VaultSocketTransport("connected.sock")).score(token, "ticket", data)
            assert lost.value.code == E.EXECUTION_UNKNOWN
            assert process.wait(timeout=5) == 73
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)

    reopened = LockboxLedger(ledger.path)
    reopened.retract("ticket")
    assert reopened.ticket_state("ticket") == TicketState.PRE_READ_BURNED

    def forbid_read(_: LockboxManifest) -> tuple[float, ...]:
        pytest.fail("A burned ticket caused protected labels to be read again")

    restarted = BlindVaultService(auth, reopened, forbid_read, signing_key=key)
    with pytest.raises(ProtocolError) as consumed:
        BlindVaultClient(restarted).score(token, "ticket", data)
    assert consumed.value.code == E.LOCKBOX_EXHAUSTED
    with pytest.raises(ProtocolError) as duplicate:
        reopened.mint("new-ticket", replace(manifest, release_id="renamed"), principal_id="worker:predictor")
    assert duplicate.value.code == E.LOCKBOX_EXHAUSTED


def test_parallel_vault_submissions_read_sealed_labels_once(
    auth: PrincipalAuthenticator, vault_setup: _VaultSetup,
) -> None:
    ledger, _, token, key = vault_setup
    entered, finish = Event(), Event()
    reads = []

    def labels(manifest: LockboxManifest) -> tuple[float, ...]:
        reads.append(manifest.release_id)
        entered.set()
        assert finish.wait(5)
        return (1.0, 2.0, 3.0)

    client = BlindVaultClient(BlindVaultService(auth, ledger, labels, signing_key=key))
    data = encode_predictions([1.0, 2.0, 3.0])
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.score, token, "ticket", data)
        try:
            assert entered.wait(5)
            with pytest.raises(ProtocolError) as denied:
                pool.submit(client.score, token, "ticket", data).result(timeout=5)
            assert denied.value.code == E.LOCKBOX_EXHAUSTED
        finally:
            finish.set()
        assert first.result(timeout=5).score == 0.0
    assert reads == ["release"]


def test_vault_over_private_unix_socket(
    auth: PrincipalAuthenticator, vault_setup: _VaultSetup, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger, _, token, key = vault_setup
    vault = BlindVaultService(auth, ledger, lambda _: (0.0, 0.0, 0.0), signing_key=key)
    # AF_UNIX address length includes the entire path, so use a short private directory.
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        path = Path(directory) / "vault.sock"
        transport = VaultSocketTransport(path)
        client = BlindVaultClient(transport)
        contour = d.IsolationContour.L2_BLIND_VAULT
        provider = ProfileIsolationProvider({contour: L2BlindVaultBoundary(transport)})
        with pytest.raises(ProtocolError) as same_uid:
            _boundary(provider, contour)
        assert same_uid.value.http_status == 412
        data = encode_predictions([0.0, 1.0, 2.0])
        try:
            server = VaultUnixServer(path, vault)
        except PermissionError as error:
            if error.errno not in (EACCES, EPERM):
                raise
            # A sandbox can forbid listener binds while allowing connected Unix sockets.
            server_socket, client_socket = socket.socketpair()
            with server_socket, client_socket:
                server_socket.settimeout(5)
                client_socket.settimeout(5)

                @contextmanager
                def connect(_transport: VaultSocketTransport) -> Iterator[socket.socket]:
                    yield client_socket

                monkeypatch.setattr(VaultSocketTransport, "_connect", connect)
                listener = Thread(target=_VaultHandler, args=(server_socket, "local", SimpleNamespace(vault=vault)))
                listener.start()
                try:
                    assert client.score(token, "ticket", data).score == 1.0
                finally:
                    listener.join(timeout=5)
        else:
            with server:
                listener = Thread(target=server.handle_request)
                listener.start()
                try:
                    assert client.score(token, "ticket", data).score == 1.0
                finally:
                    listener.join(timeout=5)
        assert not listener.is_alive()
        assert not path.exists()


def _generate_vault_certificates(tmp_path: Path, openssl: _OpenSSL) -> None:
    """Create the CA and its server and client certificates."""
    def generate(*args: str) -> bytes:
        return openssl(*args, cwd=tmp_path)

    (tmp_path / "ca.cnf").write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=ca\n[dn]\n[ca]\n"
        "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n"
    )
    generate("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=vault-test-ca", "-days", "1",
             "-config", "ca.cnf", "-keyout", "ca.key", "-out", "ca.pem")
    for name in ("server", "client"):
        generate("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={name}",
                 "-keyout", f"{name}.key", "-out", f"{name}.csr")
        extensions = tmp_path / f"{name}.ext"
        extensions.write_text(
            "basicConstraints=critical,CA:FALSE\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"
            + ("subjectAltName=DNS:localhost\nextendedKeyUsage=serverAuth\n" if name == "server"
               else "extendedKeyUsage=clientAuth\n")
        )
        generate("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
                 "-days", "1", "-extfile", extensions.name, "-out", f"{name}.pem")


@contextmanager
def _handle_vault_requests(receive: Callable[[], None], count: int = 1) -> Iterator[None]:
    """Dispatch a fixed number of requests while the client runs on the test thread."""
    def receive_requests() -> None:
        for _ in range(count):
            receive()

    runner = Thread(target=receive_requests, daemon=True)
    runner.start()
    try:
        yield
    finally:
        runner.join(timeout=5)
    assert not runner.is_alive()


def test_vault_closes_accepted_socket_when_timeout_setup_fails(
    auth: PrincipalAuthenticator, vault_setup: _VaultSetup, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TimeoutSetupFailure(socket.socket):
        def settimeout(self, value: float | None) -> None:
            raise OSError("Unable to configure the socket timeout")

    ledger, _, _, key = vault_setup
    vault = BlindVaultService(auth, ledger, lambda _: (0.0, 0.0, 0.0), signing_key=key)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.verify_mode = ssl.CERT_REQUIRED
    address = ("127.0.0.1", 0)
    left, right = socket.socketpair()
    with left, right, TimeoutSetupFailure(fileno=left.detach()) as accepted:
        monkeypatch.setattr(socketserver.TCPServer, "server_bind", lambda _: None)
        monkeypatch.setattr(socketserver.TCPServer, "server_activate", lambda _: None)
        monkeypatch.setattr(socketserver.TCPServer, "get_request", lambda _: (accepted, address))
        with VaultTLSServer(address, vault, tls) as server:
            with pytest.raises(OSError, match="Unable to configure the socket timeout"):
                server.get_request()
            assert accepted.fileno() == -1


def test_vault_mutual_tls_requires_client_certificate(
    auth: PrincipalAuthenticator, vault_setup: _VaultSetup, openssl: _OpenSSL,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _generate_vault_certificates(tmp_path, openssl)
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(tmp_path / "server.pem", tmp_path / "server.key")
    server_tls.load_verify_locations(tmp_path / "ca.pem")
    ledger, _, token, key = vault_setup
    vault = BlindVaultService(auth, ledger, lambda _: (1.0, 1.0, 1.0), signing_key=key)
    with pytest.raises(ValueError):
        VaultTLSServer(("127.0.0.1", 0), vault, server_tls)
    server_tls.verify_mode = ssl.CERT_REQUIRED
    client_tls = ssl.create_default_context(cafile=str(tmp_path / "ca.pem"))
    data = encode_predictions([1.0, 1.0, 1.0])
    address = ("127.0.0.1", 0)
    try:
        server = VaultTLSServer(address, vault, server_tls)
        server.timeout = 5
        receive = server.handle_request
    except PermissionError as error:
        if error.errno not in (EACCES, EPERM):
            raise
        # Keep the real TLS handshake and framing over an already-connected socket pair.
        accepting: SimpleQueue[socket.socket] = SimpleQueue()

        def connect(_address: tuple[str, int], timeout: float) -> socket.socket:
            server_socket, client_socket = socket.socketpair()
            client_socket.settimeout(timeout)
            accepting.put(server_socket)
            return client_socket

        monkeypatch.setattr(socket, "create_connection", connect)
        monkeypatch.setattr(socketserver.TCPServer, "server_bind", lambda _: None)
        monkeypatch.setattr(socketserver.TCPServer, "server_activate", lambda _: None)
        monkeypatch.setattr(socketserver.TCPServer, "get_request", lambda _: (accepting.get(timeout=5), address))
        server = VaultTLSServer(address, vault, server_tls)
        receive = server._handle_request_noblock
    with server:
        transport = VaultSocketTransport(server.server_address, context=client_tls, server_hostname="localhost")
        contour = d.IsolationContour.L2_BLIND_VAULT
        provider = ProfileIsolationProvider({contour: L2BlindVaultBoundary(transport)})

        with _handle_vault_requests(receive):
            with pytest.raises(ProtocolError) as no_client_cert:
                _boundary(provider, contour)
            assert no_client_cert.value.http_status == 412
            assert ledger.ticket_state("ticket") == TicketState.MINTED
        client_tls.load_cert_chain(tmp_path / "client.pem", tmp_path / "client.key")
        with _handle_vault_requests(receive):
            plan, boundary = _boundary(provider, contour)
        with _handle_vault_requests(receive):
            attestation = provider.attest(boundary.ref, boundary.nonce)
        assert attestation.label_confidentiality and attestation.scorer_integrity and attestation.journal_integrity
        assert attestation.credential_isolation and attestation.durability
        assert not attestation.process_containment and not attestation.device_exclusivity
        with _handle_vault_requests(receive):
            with pytest.raises(ProtocolError) as commands_forbidden:
                provider.run(boundary.ref, boundary.nonce, ("/bin/true",))
            assert commands_forbidden.value.http_status == 412
        with _handle_vault_requests(receive, count=2):
            score = provider.score_predictions(boundary.ref, boundary.nonce, token, "ticket", data)
        assert score.score == 0.0 and verify_score_receipt(key, score)
        with _handle_vault_requests(receive):
            with pytest.raises(ProtocolError) as replay:
                transport.score(token, "ticket", score.nonce, data)
            assert replay.value.http_status == 403
        assert provider.destroy(boundary.ref, plan.fence).destroyed
