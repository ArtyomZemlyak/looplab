"""Trusted scorer-side ticket ledger. Keep its database and key outside the authority host."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import sqlite3
import stat

from looplab.packs.trust.alpha_spending import AlphaSpendingLedger, SealedScore, verify_private_sqlite_files
from looplab.protocol import dto as d
from looplab.protocol.commands import decode_value
from looplab.protocol.errors import ErrorCode, ProtocolError

Receipt = d.ProtectedAdmission | d.ProtectedDisclosure
_STATISTICAL_RESERVED_KEYS = frozenset({
    "family_id", "tier", "release_id", "wave_id", "slot_id", "outcome", "alpha", "rejected",
})


def _parse_statistical_score(raw: bytes) -> tuple[SealedScore, dict[str, object]]:
    """Require a typed UTF-8 JSON score+p_value payload for statistical vault commitments."""
    if not isinstance(raw, bytes) or not raw:
        raise ValueError("Protected scorer must return nonempty UTF-8 JSON bytes")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Protected statistical scorer must emit valid JSON") from exc
    if not isinstance(parsed, Mapping) or "score" not in parsed or "p_value" not in parsed:
        raise ValueError("Protected statistical scorer must return finite 'score' and 'p_value'")
    if set(parsed) & _STATISTICAL_RESERVED_KEYS:
        raise ValueError("Protected scorer cannot override statistical ledger fields")
    sealed = SealedScore(parsed["score"], parsed["p_value"])
    extras = {key: value for key, value in parsed.items() if key not in {"score", "p_value"}}
    d.canonical_json(extras)
    return sealed, extras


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
        alpha_ledger: AlphaSpendingLedger | None = None,
    ) -> None:
        self.path = path.absolute()
        self.signer = signer
        self.registered = registered
        self.authorize = authorize
        self.alpha_ledger = alpha_ledger
        verify_private_sqlite_files(self.path)
        if create:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.path, flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
                    raise PermissionError("Protected vault requires private 0600 regular file permissions")
            finally:
                os.close(fd)
        with self._transaction() as db:
            if not create:
                db.execute("SELECT state, prediction_digest, result FROM protected_tickets LIMIT 0")
                db.execute("SELECT digest, slot_count FROM protected_releases LIMIT 0")
                self._ensure_columns(db)
                return
            db.execute("""
                CREATE TABLE IF NOT EXISTS protected_tickets(
                    ticket TEXT PRIMARY KEY, binding BLOB NOT NULL, scope_key TEXT NOT NULL,
                    release TEXT NOT NULL, wave_id TEXT, release_id TEXT, slot TEXT NOT NULL,
                    prediction_digest TEXT NOT NULL, state TEXT NOT NULL, result BLOB,
                    alpha_synced INTEGER NOT NULL DEFAULT 0, UNIQUE(scope_key, slot)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS protected_releases(
                    scope_key TEXT PRIMARY KEY, digest TEXT NOT NULL, wave_id TEXT, release_id TEXT,
                    tier TEXT NOT NULL, admissions_digest TEXT NOT NULL, slot_count INTEGER NOT NULL
                )
            """)

    @staticmethod
    def _ensure_columns(db: sqlite3.Connection) -> None:
        ticket_cols = {row[1] for row in db.execute("PRAGMA table_info(protected_tickets)")}
        if "alpha_synced" not in ticket_cols:
            db.execute("ALTER TABLE protected_tickets ADD COLUMN alpha_synced INTEGER NOT NULL DEFAULT 0")
        if "scope_key" not in ticket_cols:
            db.execute("ALTER TABLE protected_tickets ADD COLUMN scope_key TEXT NOT NULL DEFAULT ''")
            db.execute("UPDATE protected_tickets SET scope_key = release WHERE scope_key = ''")
        if "wave_id" not in ticket_cols:
            db.execute("ALTER TABLE protected_tickets ADD COLUMN wave_id TEXT")
        if "release_id" not in ticket_cols:
            db.execute("ALTER TABLE protected_tickets ADD COLUMN release_id TEXT")
        release_cols = {row[1] for row in db.execute("PRAGMA table_info(protected_releases)")}
        if "scope_key" not in release_cols:
            db.execute("ALTER TABLE protected_releases ADD COLUMN scope_key TEXT NOT NULL DEFAULT ''")
            db.execute("UPDATE protected_releases SET scope_key = digest WHERE scope_key = ''")
        if "wave_id" not in release_cols:
            db.execute("ALTER TABLE protected_releases ADD COLUMN wave_id TEXT")
        if "release_id" not in release_cols:
            db.execute("ALTER TABLE protected_releases ADD COLUMN release_id TEXT")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        verify_private_sqlite_files(self.path)
        if self.path.exists():
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.path, flags)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
                    raise PermissionError("Protected vault requires private 0600 regular file permissions")
            finally:
                os.close(fd)
        db = sqlite3.connect(f"{self.path.as_uri()}?mode=rw", uri=True, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def _resolve_statistical_scope(
        self, binding: d.ProtectedBinding, allowed_slots: tuple[str, ...], wave_id: str | None,
    ) -> tuple[str | None, str | None]:
        if self.alpha_ledger is None:
            if binding.tier == d.InferentialTier.FINAL_LOCKBOX and wave_id is not None:
                raise ValueError("Final lockbox does not take a wave identifier")
            return None, wave_id
        found = self.alpha_ledger.release_for_digest(binding.release_digest)
        if found is None:
            raise ProtocolError(
                ErrorCode.ADMISSION_REFUSED, "Release digest is not registered in the statistical ledger",
            )
        release_id, release_kind = found
        if binding.tier == d.InferentialTier.CONFIRMATORY_WAVE:
            if release_kind != "confirmatory":
                raise ProtocolError(
                    ErrorCode.ADMISSION_REFUSED, "Confirmatory wave requires a registered confirmatory release",
                )
            enrolled_wave_id, _wave_no, enrolled_arms = self.alpha_ledger.wave_enrollment(release_id, wave_id=wave_id)
            if tuple(sorted(allowed_slots)) != enrolled_arms:
                raise ProtocolError(
                    ErrorCode.ADMISSION_REFUSED, "Allowed slots do not match the preregistered wave arm family",
                )
            return release_id, enrolled_wave_id
        if release_kind != "lockbox" or wave_id is not None:
            raise ProtocolError(
                ErrorCode.ADMISSION_REFUSED, "Final lockbox requires a registered fresh lockbox release",
            )
        try:
            self.alpha_ledger.validate_lockbox_ready(release_id)
        except ValueError as exc:
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, str(exc)) from exc
        return release_id, None

    def admit(
        self, actor: d.AccessContext, binding: d.ProtectedBinding, *, prediction_digest: str,
        allowed_slots: tuple[str, ...], wave_id: str | None = None,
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
        release_id, resolved_wave_id = self._resolve_statistical_scope(binding, allowed_slots, wave_id)
        scope_key = (
            f"{binding.release_digest}:{resolved_wave_id}"
            if binding.tier == d.InferentialTier.CONFIRMATORY_WAVE and resolved_wave_id
            else binding.release_digest
        )
        frozen_slots = d.content_digest((
            binding.namespace_id, binding.study_id, resolved_wave_id, tuple(sorted(allowed_slots)),
        ))
        frozen = d.canonical_json(binding)
        with self._transaction() as db:
            if binding.tier == d.InferentialTier.FINAL_LOCKBOX:
                prior_lockbox = db.execute(
                    "SELECT scope_key FROM protected_releases WHERE digest = ?", (binding.release_digest,),
                ).fetchone()
                if prior_lockbox is not None and prior_lockbox[0] != scope_key:
                    raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "Lockbox release was already frozen")
            db.execute(
                "INSERT OR IGNORE INTO protected_releases "
                "(scope_key, digest, wave_id, release_id, tier, admissions_digest, slot_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (scope_key, binding.release_digest, resolved_wave_id, release_id,
                 binding.tier, frozen_slots, len(allowed_slots)),
            )
            release = db.execute(
                "SELECT digest, wave_id, tier, admissions_digest, slot_count "
                "FROM protected_releases WHERE scope_key = ?",
                (scope_key,),
            ).fetchone()
            if release != (binding.release_digest, resolved_wave_id, binding.tier, frozen_slots, len(allowed_slots)):
                raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "Release policy was already frozen")
            db.execute(
                "INSERT OR IGNORE INTO protected_tickets "
                "(ticket, binding, scope_key, release, wave_id, release_id, slot, prediction_digest, state, result) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'MINTED', NULL)",
                (binding.lockbox_ticket, frozen, scope_key, binding.release_digest,
                 resolved_wave_id, release_id, binding.slot_id, prediction_digest),
            )
            row = db.execute(
                "SELECT binding, scope_key, prediction_digest FROM protected_tickets WHERE ticket = ?",
                (binding.lockbox_ticket,),
            ).fetchone()
            if row != (frozen, scope_key, prediction_digest):
                raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "Protected slot is already assigned")
        receipt = d.ProtectedAdmission(binding, "")
        return replace(receipt, signature=self.signer.sign(receipt))

    def score(
        self, actor: d.AccessContext, admission: d.ProtectedAdmission, predictions: bytes,
        scorer: Callable[[d.ProtectedBinding, bytes], bytes],
    ) -> None:
        binding = admission.binding
        if (actor.namespace_id != binding.namespace_id or not actor.principal_id or not actor.session_id
            or not self.authorize(actor, "score", binding)
            or not self.signer.verify(admission) or not self.registered(binding)):
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Protected scorer grant is missing")
        frozen_binding = d.canonical_json(binding)
        with self._transaction() as db:
            meta = db.execute(
                "SELECT scope_key, wave_id, release_id, state, alpha_synced FROM protected_tickets "
                "WHERE ticket = ? AND binding = ? AND prediction_digest = ?",
                (binding.lockbox_ticket, frozen_binding, sha256(predictions).hexdigest()),
            ).fetchone()
            if meta is None:
                raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "Ticket is unknown or binding differs")
            scope_key, wave_id, release_id, state, synced = meta
            if state == "SCORED" and not synced and self.alpha_ledger is not None:
                self._sync_score(db, binding)
                return
            if state != "MINTED":
                raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "Ticket is spent")
            if binding.tier == d.InferentialTier.CONFIRMATORY_WAVE:
                assigned = db.execute(
                    "SELECT binding FROM protected_tickets WHERE scope_key = ? ORDER BY slot",
                    (scope_key,),
                ).fetchall()
                count, = db.execute(
                    "SELECT slot_count FROM protected_releases WHERE scope_key = ?", (scope_key,),
                ).fetchone() or (0,)
                if not count or count != len(assigned) or not all(
                    self.registered(decode_value(d.ProtectedBinding, json.loads(row[0]))) for row in assigned
                ):
                    raise ProtocolError(ErrorCode.EMBARGO_ACTIVE, "The protected wave is not fully registered")
            if self.alpha_ledger is not None and binding.tier == d.InferentialTier.FINAL_LOCKBOX:
                assert release_id is not None
                self.alpha_ledger.begin_lockbox_burn(release_id, binding.slot_id)
            burned = db.execute("""
                UPDATE protected_tickets SET state = 'PRE_READ_BURNED'
                WHERE ticket = ? AND binding = ? AND prediction_digest = ? AND state = 'MINTED'
            """, (binding.lockbox_ticket, frozen_binding, sha256(predictions).hexdigest())).rowcount
            if burned != 1:
                raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "Ticket is spent or predictions differ")
        # Commit before the scorer can access labels, including if the worker crashes while scoring.
        sealed: SealedScore | None = None
        try:
            result = scorer(binding, predictions)
            if not isinstance(result, bytes) or not result:
                raise ValueError("Protected scorer must return the exact immutable result bytes")
            if self.alpha_ledger is not None:
                sealed, extras = _parse_statistical_score(result)
                result = d.canonical_json({"score": sealed.score, "p_value": sealed.p_value, "details": extras})
        except Exception:
            if self.alpha_ledger is not None and binding.tier == d.InferentialTier.FINAL_LOCKBOX:
                self.alpha_ledger.finish_lockbox_burn(None)
            raise
        with self._transaction() as db:
            updated = db.execute(
                "UPDATE protected_tickets SET state = 'SCORED', result = ? "
                "WHERE ticket = ? AND binding = ? AND state = 'PRE_READ_BURNED'",
                (result, binding.lockbox_ticket, frozen_binding),
            ).rowcount
            if updated != 1:
                current = db.execute(
                    "SELECT state FROM protected_tickets WHERE ticket = ?", (binding.lockbox_ticket,),
                ).fetchone()
                observed = current[0] if current is not None else "MISSING"
                if self.alpha_ledger is not None and binding.tier == d.InferentialTier.FINAL_LOCKBOX:
                    assert release_id is not None
                    self.alpha_ledger.invalidate_unburned_or_burned_lockbox(release_id, binding.slot_id)
                raise ProtocolError(
                    ErrorCode.EXECUTION_UNKNOWN,
                    f"Protected ticket settled concurrently before score commit (state={observed})",
                )
        if self.alpha_ledger is not None:
            with self._transaction() as db:
                self._sync_score(db, binding)

    def _sync_score(self, db: sqlite3.Connection, binding: d.ProtectedBinding) -> None:
        """Replay the committed result only. Never invoke a plaintext reader on this path."""
        assert self.alpha_ledger is not None
        row = db.execute(
            "SELECT wave_id, release_id, result FROM protected_tickets WHERE ticket=? AND binding=? "
            "AND state='SCORED' AND alpha_synced=0",
            (binding.lockbox_ticket, d.canonical_json(binding)),
        ).fetchone()
        if not row:
            return
        wave, release, raw = row
        stored = json.loads(raw)
        sealed = SealedScore(stored["score"], stored["p_value"])
        found = self.alpha_ledger.release_for_digest(binding.release_digest)
        if not found or found[0] != release:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Statistical release differs")
        if binding.tier == d.InferentialTier.CONFIRMATORY_WAVE:
            self.alpha_ledger.wave_enrollment(release, wave_id=wave)
            self.alpha_ledger.settle_slot(wave, binding.slot_id, sealed)
        else:
            self.alpha_ledger.require_lockbox(release, binding.slot_id, sealed)
            self.alpha_ledger.finish_lockbox_burn(sealed)
        db.execute("UPDATE protected_tickets SET alpha_synced=1 WHERE ticket=?", (binding.lockbox_ticket,))

    def invalidate(self, actor: d.AccessContext, binding: d.ProtectedBinding) -> None:
        """Permanently settle an unusable registered slot without refunding its ticket."""
        self._require_owner(actor, "invalidate", binding)
        frozen_binding = d.canonical_json(binding)
        with self._transaction() as db:
            meta = db.execute(
                "SELECT wave_id, release_id FROM protected_tickets WHERE ticket = ? AND binding = ?",
                (binding.lockbox_ticket, frozen_binding),
            ).fetchone()
            changed = db.execute("""
                UPDATE protected_tickets SET state = 'INVALIDATED', result = NULL
                WHERE ticket = ? AND binding = ? AND state IN ('MINTED', 'PRE_READ_BURNED', 'INVALIDATED')
            """, (binding.lockbox_ticket, frozen_binding)).rowcount
            if not changed or meta is None:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "The protected slot cannot be invalidated")
            wave_id, release_id = meta
        if self.alpha_ledger is not None:
            if binding.tier == d.InferentialTier.CONFIRMATORY_WAVE:
                assert wave_id is not None
                self.alpha_ledger.retract_slot(wave_id, binding.slot_id)
            else:
                assert release_id is not None
                self.alpha_ledger.invalidate_unburned_or_burned_lockbox(release_id, binding.slot_id)

    def _require_owner(self, actor: d.AccessContext, action: str, binding: d.ProtectedBinding) -> None:
        if (actor.namespace_id != binding.namespace_id or actor.role != "owner" or not actor.session_id
            or not self.authorize(actor, action, binding) or not self.registered(binding)):
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Protected action is outside the owner grant")

    def disclose(
        self, actor: d.AccessContext, binding: d.ProtectedBinding, write_artifact: Callable[[bytes], d.ArtifactRef],
    ) -> d.ProtectedDisclosure:
        self._require_owner(actor, "disclose", binding)
        with self._transaction() as db:
            if self.alpha_ledger is not None:
                self._sync_score(db, binding)
            row = db.execute("""
                SELECT t.state, t.result, t.wave_id, t.release_id
                FROM protected_tickets t JOIN protected_releases r ON t.scope_key = r.scope_key
                WHERE t.ticket = ? AND t.binding = ? AND t.state IN ('SCORED', 'INVALIDATED')
                AND r.slot_count = (SELECT count(*) FROM protected_tickets s
                                    WHERE s.scope_key = r.scope_key AND s.state IN ('SCORED', 'INVALIDATED'))
            """, (binding.lockbox_ticket, d.canonical_json(binding))).fetchone()
        if row is None:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "No protected disclosure is available")
        ticket_state, stored_result, wave_id, release_id = row
        if self.alpha_ledger is not None:
            view = (
                self.alpha_ledger.wave_view(wave_id)
                if binding.tier == d.InferentialTier.CONFIRMATORY_WAVE
                else self.alpha_ledger.lockbox_view()
            )
            slot_view = next((slot for slot in view.slots if slot.arm_id == binding.slot_id), None)
            if view.state != "RELEASED" or slot_view is None:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Statistical ledger embargo is still active")
            details: Mapping[str, object] = {}
            if ticket_state == "SCORED" and stored_result:
                details = json.loads(stored_result).get("details", {})
            payload: dict[str, object] = {
                "family_id": self.alpha_ledger.family_id,
                "tier": binding.tier.value,
                "release_id": release_id,
                "wave_id": wave_id,
                "slot_id": slot_view.arm_id,
                "outcome": slot_view.state,
                "alpha": view.alpha,
                "score": slot_view.score,
                "p_value": slot_view.p_value,
                "rejected": slot_view.rejected,
            }
            if details:
                payload["details"] = details
            result = d.canonical_json(payload)
        else:
            result = d.canonical_json({"outcome": "INVALIDATED"}) if ticket_state == "INVALIDATED" else stored_result
        ref = write_artifact(result)
        if ref.sha256 != sha256(result).hexdigest():
            raise ValueError("Disclosed artifact digest differs from the scored result")
        receipt = d.ProtectedDisclosure(binding, ref, "")
        return replace(receipt, signature=self.signer.sign(receipt))
