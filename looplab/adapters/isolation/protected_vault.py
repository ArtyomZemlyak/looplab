"""Trusted scorer-side ticket ledger. Keep its database and key outside the authority host."""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import hmac
from pathlib import Path
import sqlite3

from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError


Receipt = d.ProtectedAdmission | d.ProtectedDisclosure


class ProtectedSigner:
    def __init__(self, key: bytes) -> None:
        if len(key) < 32:
            raise ValueError("A protected receipt key needs at least 32 bytes")
        self._key = key

    def sign(self, receipt: Receipt) -> str:
        data = (type(receipt).__name__, replace(receipt, signature=""))
        return hmac.digest(self._key, d.canonical_json(data), "sha256").hex()

    def verify(self, receipt: Receipt) -> bool:
        return receipt.signature.isascii() and hmac.compare_digest(self.sign(receipt), receipt.signature)


class ProtectedVault:
    """Hold protected results privately until an independently authorized disclosure."""

    def __init__(
        self, path: Path, signer: ProtectedSigner, *,
        registered: Callable[[d.ProtectedBinding], bool],
        authorize: Callable[[d.AccessContext, str, d.ProtectedBinding], bool],
        create: bool = False,
    ) -> None:
        self.path = path.absolute()
        self.signer = signer
        self.registered = registered
        self.authorize = authorize
        with self._transaction(create=create) as db:
            if not create:
                db.execute("SELECT state, prediction_digest, result FROM protected_tickets LIMIT 0")
                db.execute("SELECT digest, slot_count FROM protected_releases LIMIT 0")
                return
            db.execute("""
                CREATE TABLE IF NOT EXISTS protected_tickets(
                    ticket TEXT PRIMARY KEY, binding BLOB NOT NULL, release TEXT NOT NULL, slot TEXT NOT NULL,
                    prediction_digest TEXT NOT NULL, state TEXT NOT NULL, result BLOB, UNIQUE(release, slot)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS protected_releases(
                    digest TEXT PRIMARY KEY, tier TEXT NOT NULL,
                    admissions_digest TEXT NOT NULL, slot_count INTEGER NOT NULL
                )
            """)

    @contextmanager
    def _transaction(self, *, create: bool = False):
        mode = "rwc" if create else "rw"
        db = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def admit(
        self, actor: d.AccessContext, binding: d.ProtectedBinding, *, prediction_digest: str,
        allowed_slots: tuple[str, ...],
    ) -> d.ProtectedAdmission:
        if (actor.namespace_id != binding.namespace_id or actor.role != "owner" or not actor.session_id
            or not self.authorize(actor, "admit", binding)):
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Protected admission is outside the owner grant")
        if (binding.tier not in (d.InferentialTier.CONFIRMATORY_WAVE, d.InferentialTier.FINAL_LOCKBOX)
            or prediction_digest != binding.prediction_digest or not binding.lockbox_ticket
            or not allowed_slots or not all(allowed_slots)
            or len(set(allowed_slots)) != len(allowed_slots) or binding.slot_id not in allowed_slots
            or binding.tier == d.InferentialTier.FINAL_LOCKBOX and len(allowed_slots) != 1
            or any(len(value) != 64 or set(value) - set("0123456789abcdef")
                   for value in (binding.release_digest, prediction_digest))):
            raise ValueError("The release, frozen predictions, and preregistered slots must be exact")
        frozen_slots = d.content_digest((binding.namespace_id, binding.study_id, tuple(sorted(allowed_slots))))
        frozen = d.canonical_json(binding)
        with self._transaction() as db:
            db.execute("INSERT OR IGNORE INTO protected_releases VALUES (?, ?, ?, ?)",
                       (binding.release_digest, binding.tier, frozen_slots, len(allowed_slots)))
            release = db.execute("SELECT tier, admissions_digest, slot_count FROM protected_releases WHERE digest = ?",
                                 (binding.release_digest,)).fetchone()
            if release != (binding.tier, frozen_slots, len(allowed_slots)):
                raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "Release policy was already frozen")
            db.execute("INSERT OR IGNORE INTO protected_tickets VALUES (?, ?, ?, ?, ?, 'MINTED', NULL)",
                       (binding.lockbox_ticket, frozen, binding.release_digest, binding.slot_id, prediction_digest))
            row = db.execute("SELECT binding, prediction_digest FROM protected_tickets WHERE ticket = ?",
                             (binding.lockbox_ticket,)).fetchone()
            if row != (frozen, prediction_digest):
                raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "Protected slot is already assigned")
        receipt = d.ProtectedAdmission(binding, "")
        return replace(receipt, signature=self.signer.sign(receipt))

    def score(
        self, actor: d.AccessContext, admission: d.ProtectedAdmission, predictions: bytes,
        scorer: Callable[[d.ProtectedBinding, bytes], bytes],
    ) -> None:
        binding = admission.binding
        if (actor.namespace_id != binding.namespace_id or not self.authorize(actor, "score", binding)
            or not self.signer.verify(admission) or not self.registered(binding)):
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Protected scorer grant is missing")
        with self._transaction() as db:
            burned = db.execute("""
                UPDATE protected_tickets SET state = 'PRE_READ_BURNED'
                WHERE ticket = ? AND binding = ? AND prediction_digest = ? AND state = 'MINTED'
            """, (binding.lockbox_ticket, d.canonical_json(binding), sha256(predictions).hexdigest())).rowcount
            if burned != 1:
                raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "Ticket is spent or predictions differ")
        # Commit before the scorer can access labels, including if the worker crashes while scoring.
        result = scorer(binding, predictions)
        if not isinstance(result, bytes) or not result:
            raise ValueError("Protected scorer must return the exact immutable result bytes")
        with self._transaction() as db:
            db.execute("UPDATE protected_tickets SET state = 'SCORED', result = ? WHERE ticket = ?",
                       (result, binding.lockbox_ticket))

    def disclose(
        self, actor: d.AccessContext, binding: d.ProtectedBinding, write_artifact: Callable[[bytes], d.ArtifactRef],
    ) -> d.ProtectedDisclosure:
        if (actor.namespace_id != binding.namespace_id or actor.role != "owner" or not actor.session_id
            or not self.authorize(actor, "disclose", binding) or not self.registered(binding)):
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Protected disclosure is outside the owner grant")
        with self._transaction() as db:
            row = db.execute("""
                SELECT t.result FROM protected_tickets t JOIN protected_releases r ON t.release = r.digest
                WHERE t.ticket = ? AND t.binding = ? AND t.state = 'SCORED'
                AND r.slot_count = (SELECT count(*) FROM protected_tickets s
                                    WHERE s.release = r.digest AND s.state = 'SCORED')
            """, (binding.lockbox_ticket, d.canonical_json(binding))).fetchone()
        if row is None:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "No protected disclosure is available")
        ref = write_artifact(row[0])
        if ref.sha256 != sha256(row[0]).hexdigest():
            raise ValueError("Disclosed artifact digest differs from the scored result")
        receipt = d.ProtectedDisclosure(binding, ref, "")
        return replace(receipt, signature=self.signer.sign(receipt))
