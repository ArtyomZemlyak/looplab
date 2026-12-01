"""One-shot physically isolated Lockbox Disclosure Guard (OPEN-86-16).

Enforces strict single-disclosure semantics for final holdout / lockbox evaluation:
1. Physical isolation: sealed holdout bytes are stored authenticated-encrypted inside a private
   vault (with 0o000 resting mode where supported) and guarded by an executable Python audit-hook
   fence for training subprocesses; training principals never receive plaintext or read access.
2. Dev Composite Gate prerequisite: disclosure requires an HMAC-signed Dev Gate receipt whose
   signed payload attests ``gate_verdict == "PASS"``, ``promotion_allowed is True``, exact
   ``producer_sha256`` and non-invalidated evidence lineage.
3. Atomic one-shot ledger across races and crashes: concurrent claims with the same ``claim_key``
   and frozen triple ``(producer_sha256, holdout_sha256, gate_receipt_sha256)`` issue a single
   underlying read and replay the identical receipt across restarts; attempting a second disclosure
   for another model is blocked unless an HMAC-signed ``operator_override`` is recorded in the
   append-only audit log.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from looplab.core.atomicio import (
    append_jsonl_bytes_locked,
    strict_atomic_write_text,
    strict_fsync_parent,
)
from looplab.core.errors import ConfigRefusal
from looplab.core.gate_contract import canonical_digest
from looplab.core.pathsafe import is_reparse
from looplab.core.redact import redact_persisted_text

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_PROCESS_LOCK = threading.Lock()


class LockboxAccessDenied(ConfigRefusal):
    """Raised before any sealed holdout read when principal, gate or one-shot rules refuse access."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@contextmanager
def _vault_interprocess_lock(lock_path: Path):
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _PROCESS_LOCK:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX)
            except ImportError:
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            yield
        finally:
            try:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
            except ImportError:
                import msvcrt
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            os.close(fd)


def _stream_xor(data: bytes, key: bytes, nonce: bytes) -> bytes:
    """Deterministic SHA-256 counter-mode keystream for local vault sealing."""
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        block = hmac.digest(key, nonce + counter.to_bytes(8, "big"), "sha256")
        chunk = data[offset:offset + 32]
        for idx, byte in enumerate(chunk):
            out[offset + idx] = byte ^ block[idx]
        offset += len(chunk)
        counter += 1
    return bytes(out)


def sign_dev_gate_receipt(
    *,
    gate_signing_key: str,
    producer_id: str,
    producer_sha256: str,
    holdout_id: str,
    gate_verdict: str,
    contract_digest: str,
    evidence_digest: str,
) -> dict:
    """Create an operator-signed Dev Composite Gate receipt for lockbox verification."""
    payload = {
        "version": 1,
        "producer_id": producer_id,
        "producer_sha256": producer_sha256,
        "holdout_id": holdout_id,
        "gate_verdict": gate_verdict,
        "promotion_allowed": gate_verdict == "PASS",
        "contract_digest": contract_digest,
        "evidence_digest": evidence_digest,
    }
    payload_sha = canonical_digest(payload)
    sig = hmac.new(
        gate_signing_key.encode("utf-8"),
        payload_sha.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "version": 1,
        "signed_payload": payload,
        "signed_payload_sha256": payload_sha,
        "signature": sig,
    }


def sign_lockbox_override(
    *,
    override_signing_key: str,
    override_id: str,
    approved_by: str,
    reason: str,
    producer_sha256: str,
    holdout_sha256: str,
) -> dict:
    """Create an audited operator override authorizing a new lockbox disclosure epoch."""
    payload = {
        "version": 1,
        "override_id": override_id,
        "approved_by": approved_by,
        "reason": reason,
        "producer_sha256": producer_sha256,
        "holdout_sha256": holdout_sha256,
    }
    payload_sha = canonical_digest(payload)
    sig = hmac.new(
        override_signing_key.encode("utf-8"),
        payload_sha.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "version": 1,
        "payload": payload,
        "payload_sha256": payload_sha,
        "signature": sig,
    }


def run_under_training_lockbox_fence(vault_dir: Path, argv: list[str], *, cwd: Path | None = None,
                                     timeout: float = 10.0) -> subprocess.CompletedProcess:
    """Execute a training/candidate Python command with an audit hook blocking any vault open."""
    vault_resolved = str(Path(vault_dir).resolve())
    with tempfile.TemporaryDirectory(prefix="looplab-lockbox-fence-") as fence_dir:
        site_file = Path(fence_dir) / "sitecustomize.py"
        site_file.write_text(
            "import os, sys\n"
            f"_VAULT = {vault_resolved!r}\n"
            "def _hook(event, args):\n"
            "    if event == 'open' and args:\n"
            "        p = args[0]\n"
            "        if isinstance(p, (str, bytes, os.PathLike)):\n"
            "            s = os.fsdecode(p)\n"
            "            real = os.path.realpath(s)\n"
            "            if real == _VAULT or real.startswith(_VAULT + os.sep):\n"
            "                raise PermissionError('lockbox vault access denied to training principal')\n"
            "sys.addaudithook(_hook)\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{fence_dir}{os.pathsep}{existing_pp}" if existing_pp else fence_dir
        env["CUDA_VISIBLE_DEVICES"] = ""
        return subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )


class LockboxDisclosureGuard:
    """Physically isolated, crash-safe one-shot holdout disclosure guard."""

    def __init__(
        self,
        vault_dir: Path,
        *,
        seal_key: str,
        gate_signing_key: str,
        evaluator_token: str,
        override_signing_key: str | None = None,
    ):
        if not seal_key or not gate_signing_key or not evaluator_token:
            raise ValueError("seal_key, gate_signing_key and evaluator_token must be non-empty")
        self.vault_dir = Path(vault_dir)
        self._seal_key = seal_key.encode("utf-8")
        self._gate_key = gate_signing_key.encode("utf-8")
        self._evaluator_token_sha = hashlib.sha256(evaluator_token.encode("utf-8")).hexdigest()
        self._override_key = (override_signing_key or gate_signing_key).encode("utf-8")
        self.sealed_dir = self.vault_dir / ".sealed"
        self.blob_path = self.sealed_dir / "holdout.sealed"
        self.meta_path = self.sealed_dir / "metadata.json"
        self.state_path = self.vault_dir / "disclosure_state.json"
        self.audit_path = self.vault_dir / "disclosure_audit.jsonl"
        self.lock_path = self.vault_dir / ".lockbox.lock"

    def _audit(self, event: str, details: dict) -> None:
        self.vault_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        row = {
            "timestamp": time.time(),
            "event": event,
            **{
                k: (redact_persisted_text(v, max_chars=240) if isinstance(v, str) else v)
                for k, v in details.items()
            },
        }
        append_jsonl_bytes_locked(
            self.audit_path,
            json.dumps(row, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n",
        )

    def seal_holdout(self, *, holdout_id: str, source_file: Path,
                     remove_plaintext_source: bool = False) -> dict:
        """Encrypt and seal a holdout file into the vault before any evaluation begins."""
        if not isinstance(holdout_id, str) or not _ID_RE.fullmatch(holdout_id):
            raise LockboxAccessDenied("holdout_invalid", "invalid holdout_id")
        src = Path(source_file)
        if is_reparse(src.lstat()) or not src.is_file():
            raise LockboxAccessDenied("holdout_invalid", "holdout source must be a regular file")
        plaintext = src.read_bytes()
        holdout_sha = hashlib.sha256(plaintext).hexdigest()
        nonce = os.urandom(16)
        ciphertext = _stream_xor(plaintext, self._seal_key, nonce)
        mac = hmac.digest(self._seal_key, nonce + ciphertext, "sha256").hex()

        with _vault_interprocess_lock(self.lock_path):
            self.sealed_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.blob_path.exists():
                try:
                    os.chmod(self.blob_path, 0o600)
                except OSError:
                    pass
            self.blob_path.write_bytes(ciphertext)
            try:
                os.chmod(self.blob_path, 0o000)
            except OSError:
                pass
            meta = {
                "version": 1,
                "holdout_id": holdout_id,
                "holdout_sha256": holdout_sha,
                "nonce_hex": nonce.hex(),
                "ciphertext_mac": mac,
                "byte_length": len(plaintext),
            }
            strict_atomic_write_text(self.meta_path, json.dumps(meta, sort_keys=True))
            if not self.state_path.exists():
                initial = {
                    "version": 1,
                    "disclosed": False,
                    "epoch": 0,
                    "physical_read_count": 0,
                    "active_receipt": None,
                    "claims": {},
                }
                strict_atomic_write_text(self.state_path, json.dumps(initial, sort_keys=True))
            strict_fsync_parent(self.state_path)
            if remove_plaintext_source:
                src.unlink()
            self._audit("holdout_sealed", {"holdout_id": holdout_id, "holdout_sha256": holdout_sha})
        return {"holdout_id": holdout_id, "holdout_sha256": holdout_sha}

    def _read_unsealed_bytes_locked(self, meta: dict) -> bytes:
        try:
            os.chmod(self.blob_path, 0o400)
        except OSError:
            pass
        try:
            ciphertext = self.blob_path.read_bytes()
        finally:
            try:
                os.chmod(self.blob_path, 0o000)
            except OSError:
                pass
        nonce = bytes.fromhex(meta["nonce_hex"])
        expected_mac = meta["ciphertext_mac"]
        actual_mac = hmac.digest(self._seal_key, nonce + ciphertext, "sha256").hex()
        if not hmac.compare_digest(actual_mac, expected_mac):
            raise LockboxAccessDenied("vault_tampered", "sealed holdout MAC verification failed")
        plaintext = _stream_xor(ciphertext, self._seal_key, nonce)
        if hashlib.sha256(plaintext).hexdigest() != meta["holdout_sha256"]:
            raise LockboxAccessDenied("vault_tampered", "unsealed holdout SHA256 mismatch")
        return plaintext

    def _verify_gate_receipt(self, gate_receipt: dict, *, producer: dict, holdout_id: str,
                             invalidated_subjects: set[str]) -> str:
        if not isinstance(gate_receipt, dict):
            raise LockboxAccessDenied("gate_receipt_invalid", "gate_receipt must be an object")
        payload = gate_receipt.get("signed_payload")
        payload_sha = gate_receipt.get("signed_payload_sha256")
        signature = gate_receipt.get("signature")
        if (not isinstance(payload, dict)
                or not isinstance(payload_sha, str) or not _HEX64.fullmatch(payload_sha)
                or canonical_digest(payload) != payload_sha
                or not isinstance(signature, str) or not _HEX64.fullmatch(signature)):
            raise LockboxAccessDenied("gate_receipt_invalid", "malformed Dev Gate receipt")
        expected_sig = hmac.new(
            self._gate_key, payload_sha.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected_sig, signature):
            raise LockboxAccessDenied("gate_signature_invalid", "Dev Gate receipt signature is invalid")
        if payload.get("gate_verdict") != "PASS" or payload.get("promotion_allowed") is not True:
            raise LockboxAccessDenied(
                "dev_gate_not_passed",
                f"Lockbox requires Dev Composite Gate PASS, got {payload.get('gate_verdict')!r}",
            )
        if (payload.get("producer_id") != producer.get("producer_id")
                or payload.get("producer_sha256") != producer.get("weights_sha256")
                or payload.get("holdout_id") != holdout_id):
            raise LockboxAccessDenied(
                "gate_binding_mismatch",
                "Dev Gate receipt does not match the requested (producer, holdout) pair",
            )
        if (producer.get("producer_id") in invalidated_subjects
                or f"gate:{payload_sha}" in invalidated_subjects):
            raise LockboxAccessDenied(
                "producer_invalidated",
                "cannot disclose lockbox for an invalidated producer or withdrawn gate receipt",
            )
        return payload_sha

    def _verify_override(self, override: dict, *, producer_sha256: str, holdout_sha256: str) -> dict:
        if not isinstance(override, dict):
            raise LockboxAccessDenied("override_invalid", "operator_override must be an object")
        payload = override.get("payload")
        payload_sha = override.get("payload_sha256")
        sig = override.get("signature")
        if (not isinstance(payload, dict)
                or not isinstance(payload_sha, str) or not _HEX64.fullmatch(payload_sha)
                or canonical_digest(payload) != payload_sha
                or not isinstance(sig, str) or not _HEX64.fullmatch(sig)):
            raise LockboxAccessDenied("override_invalid", "malformed operator_override")
        expected = hmac.new(self._override_key, payload_sha.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            raise LockboxAccessDenied("override_signature_invalid", "operator_override signature invalid")
        if (payload.get("producer_sha256") != producer_sha256
                or payload.get("holdout_sha256") != holdout_sha256
                or not str(payload.get("override_id") or "").strip()
                or not str(payload.get("approved_by") or "").strip()
                or not str(payload.get("reason") or "").strip()):
            raise LockboxAccessDenied("override_binding_mismatch",
                                      "operator_override does not bind exact producer and holdout")
        return payload

    def disclose_and_score_once(
        self,
        *,
        claim_key: str,
        principal: str,
        evaluator_token: str | None,
        producer: dict,
        holdout_id: str,
        signed_gate_receipt: dict,
        scorer_fn: Callable[[bytes], dict],
        invalidated_subjects: set[str] | None = None,
        operator_override: dict | None = None,
    ) -> dict:
        """Verify principal + Dev Gate PASS and execute ``scorer_fn(holdout_bytes)`` at most once."""
        if not isinstance(claim_key, str) or not _ID_RE.fullmatch(claim_key):
            raise LockboxAccessDenied("claim_invalid", "invalid claim_key")
        if principal != "lockbox_evaluator":
            self._audit("access_denied", {"claim_key": claim_key, "principal": principal,
                                          "code": "principal_forbidden"})
            raise LockboxAccessDenied(
                "principal_forbidden",
                f"principal {principal!r} is forbidden from accessing the sealed lockbox",
            )
        token_sha = hashlib.sha256((evaluator_token or "").encode("utf-8")).hexdigest()
        if not evaluator_token or not hmac.compare_digest(token_sha, self._evaluator_token_sha):
            self._audit("access_denied", {"claim_key": claim_key, "principal": principal,
                                          "code": "evaluator_credential_invalid"})
            raise LockboxAccessDenied("evaluator_credential_invalid", "invalid lockbox evaluator token")

        if (not isinstance(producer, dict)
                or not isinstance(producer.get("producer_id"), str)
                or not isinstance(producer.get("weights_sha256"), str)
                or not _HEX64.fullmatch(producer["weights_sha256"])):
            raise LockboxAccessDenied("producer_invalid", "producer requires producer_id and weights_sha256")

        with _vault_interprocess_lock(self.lock_path):
            try:
                meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
                state = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise LockboxAccessDenied("vault_unavailable", f"lockbox vault unavailable: {exc}") from exc

            if meta.get("holdout_id") != holdout_id:
                self._audit("access_denied", {"claim_key": claim_key, "code": "holdout_mismatch"})
                raise LockboxAccessDenied("holdout_mismatch", "requested holdout_id does not match vault")

            try:
                gate_sha = self._verify_gate_receipt(
                    signed_gate_receipt,
                    producer=producer,
                    holdout_id=holdout_id,
                    invalidated_subjects=set(invalidated_subjects or ()),
                )
            except LockboxAccessDenied as exc:
                self._audit("access_denied", {"claim_key": claim_key, "code": exc.code,
                                              "producer_id": producer["producer_id"]})
                raise

            triple = {
                "producer_id": producer["producer_id"],
                "producer_sha256": producer["weights_sha256"],
                "holdout_id": holdout_id,
                "holdout_sha256": meta["holdout_sha256"],
                "gate_receipt_sha256": gate_sha,
            }
            triple_sha = canonical_digest(triple)

            existing_claim = state["claims"].get(claim_key)
            if existing_claim is not None:
                if existing_claim["triple_sha256"] != triple_sha:
                    self._audit("access_denied", {"claim_key": claim_key, "code": "claim_conflict"})
                    raise LockboxAccessDenied(
                        "claim_conflict", "claim_key already bound to a different lockbox triple"
                    )
                self._audit("disclosure_replayed", {"claim_key": claim_key, "triple_sha256": triple_sha})
                return {
                    **existing_claim,
                    "replayed": True,
                    "physical_read_count": state["physical_read_count"],
                }

            override_payload = None
            if state["disclosed"]:
                active = state.get("active_receipt") or {}
                if active.get("triple_sha256") == triple_sha and operator_override is None:
                    # Crash recovery or concurrent caller naming the exact already-disclosed triple:
                    # return the existing disclosure without reading holdout bytes a second time!
                    state["claims"][claim_key] = active
                    strict_atomic_write_text(self.state_path, json.dumps(state, sort_keys=True))
                    self._audit("disclosure_replayed", {"claim_key": claim_key, "triple_sha256": triple_sha})
                    return {
                        **active,
                        "replayed": True,
                        "physical_read_count": state["physical_read_count"],
                    }
                if operator_override is None:
                    self._audit("access_denied", {
                        "claim_key": claim_key,
                        "code": "lockbox_already_spent",
                        "producer_id": producer["producer_id"],
                    })
                    raise LockboxAccessDenied(
                        "lockbox_already_spent",
                        "lockbox was already disclosed; a second model requires a signed operator_override",
                    )
                try:
                    override_payload = self._verify_override(
                        operator_override,
                        producer_sha256=producer["weights_sha256"],
                        holdout_sha256=meta["holdout_sha256"],
                    )
                except LockboxAccessDenied as exc:
                    self._audit("access_denied", {"claim_key": claim_key, "code": exc.code})
                    raise

            plaintext = self._read_unsealed_bytes_locked(meta)
            metrics = scorer_fn(plaintext)
            if not isinstance(metrics, dict):
                raise LockboxAccessDenied("scorer_invalid", "lockbox scorer_fn must return a metrics dict")

            epoch = int(state["epoch"]) + 1
            reads = int(state["physical_read_count"]) + 1
            receipt = {
                "version": 1,
                "disclosure_id": f"lockbox-epoch-{epoch}",
                "epoch": epoch,
                "triple": triple,
                "triple_sha256": triple_sha,
                "metrics": metrics,
                "override_id": override_payload["override_id"] if override_payload else None,
                "disclosed_at": time.time(),
            }
            state["disclosed"] = True
            state["epoch"] = epoch
            state["physical_read_count"] = reads
            state["active_receipt"] = receipt
            state["claims"][claim_key] = receipt
            strict_atomic_write_text(self.state_path, json.dumps(state, sort_keys=True))
            strict_fsync_parent(self.state_path)
            self._audit(
                "operator_override_disclosed" if override_payload else "lockbox_disclosed",
                {
                    "claim_key": claim_key,
                    "epoch": epoch,
                    "producer_id": producer["producer_id"],
                    "triple_sha256": triple_sha,
                    **({"override_id": override_payload["override_id"],
                        "approved_by": override_payload["approved_by"]}
                       if override_payload else {}),
                },
            )
            return {**receipt, "replayed": False, "physical_read_count": reads}


__all__ = [
    "LockboxAccessDenied",
    "LockboxDisclosureGuard",
    "run_under_training_lockbox_fence",
    "sign_dev_gate_receipt",
    "sign_lockbox_override",
]
