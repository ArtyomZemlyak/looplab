"""Private vault ledger for one preregistered statistical family.

The judge owns the ledger, release manifests, and scoring process. Participants
receive only the public projections. Do not mount this ledger, the judge's job
queue, or its resource and event feeds in participant environments.
"""

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
import os
from pathlib import Path
import sqlite3
import stat
from sys import float_info

from looplab.protocol.dto import DatasetRelease, FrozenDTO, content_digest
from looplab.protocol.errors import ErrorCode, ProtocolError

SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT = tuple(map(Decimal, ("0.011", "0.004", "0.004", "0.003", "0.003")))
CONFIRMATORY_ALPHA = sum(SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT)
LOCKBOX_ALPHA = Decimal("0.025")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS family (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS releases (
    id TEXT PRIMARY KEY, content_digest TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL, manifest_digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS members (
    id TEXT PRIMARY KEY, release_id TEXT NOT NULL REFERENCES releases(id)
);
CREATE TABLE IF NOT EXISTS waves (
    id TEXT PRIMARY KEY, number INTEGER NOT NULL UNIQUE, release_id TEXT NOT NULL REFERENCES releases(id),
    manifest_digest TEXT NOT NULL, published INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS wave_members (
    member_id TEXT PRIMARY KEY REFERENCES members(id), wave_id TEXT NOT NULL REFERENCES waves(id)
);
CREATE TABLE IF NOT EXISTS slots (
    wave_id TEXT NOT NULL REFERENCES waves(id), arm_id TEXT NOT NULL, state TEXT NOT NULL,
    score REAL, p_value REAL, rejected INTEGER, PRIMARY KEY (wave_id, arm_id)
);
CREATE TABLE IF NOT EXISTS lockbox (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    release_id TEXT NOT NULL REFERENCES releases(id), arm_id TEXT NOT NULL, state TEXT NOT NULL,
    score REAL, p_value REAL
);
"""


@dataclass(frozen=True, slots=True)
class SealedScore:
    score: float
    p_value: float

    def __post_init__(self) -> None:
        if (
            type(self.score) not in (int, float) or not -float_info.max <= self.score <= float_info.max
            or type(self.p_value) not in (int, float) or not 0 <= self.p_value <= 1
        ):
            raise ValueError("Invalid sealed score or p-value: expected a finite score and a probability in [0, 1]")


@dataclass(frozen=True, slots=True)
class PublicSlot(FrozenDTO):
    arm_id: str
    state: str
    score: float | None = None
    p_value: float | None = None
    rejected: bool | None = None


@dataclass(frozen=True, slots=True)
class PublicInference(FrozenDTO):
    state: str
    slots: tuple[PublicSlot, ...] = ()
    alpha: str | None = None


@dataclass(frozen=True, slots=True)
class PublishedBudget:
    confirmatory_spent: Decimal
    lockbox_spent: Decimal


def _score_values(result: SealedScore | None) -> tuple[float | None, float | None]:
    """Bind finite scores as SQLite REAL values, including integers outside SQLite's integer range."""
    return (float(result.score), float(result.p_value)) if result is not None else (None, None)


def _identities(values: Iterable[str]) -> tuple[str, ...]:
    rows = tuple(values)
    if not rows or any(type(row) is not str or not row for row in rows) or len(set(rows)) != len(rows):
        raise ValueError("Expected distinct nonempty identities")
    return tuple(sorted(rows))


def _digest(value: str) -> bool:
    return len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def holm_bonferroni(
    p_values: Iterable[float], alpha: float = 0.05,
) -> tuple[tuple[float, ...], tuple[bool, ...]]:
    """Use exact rational comparisons, including Decimal and Fraction inputs."""
    from fractions import Fraction
    from numbers import Rational, Real

    def probability(value: object) -> Fraction:
        if isinstance(value, bool) or not isinstance(value, (Real, Decimal)):
            raise ValueError("Expected a finite probability")
        try:
            if isinstance(value, Decimal):
                if not value.is_finite():
                    raise ValueError("Non-finite probability")
                result = Fraction(value)
            elif isinstance(value, Rational):
                result = Fraction(value)
            else:
                result = Fraction(str(value))
        except (ArithmeticError, TypeError, ValueError, OverflowError) as error:
            raise ValueError("Invalid probability") from error
        if not 0 <= result <= 1:
            raise ValueError("Probability outside the unit interval")
        return result

    cutoff = probability(alpha)
    if not 0 < cutoff < 1:
        raise ValueError("Alpha must lie strictly between zero and one")
    try:
        values = tuple(probability(value) for value in p_values)
    except TypeError as error:
        raise ValueError("Expected a nonempty statistical family") from error
    if not values:
        raise ValueError("An empty statistical family is not admissible")
    adjusted = [Fraction(0)] * len(values)
    running = Fraction(0)
    for rank, position in enumerate(sorted(range(len(values)), key=values.__getitem__)):
        running = max(running, values[position] * (len(values) - rank))
        adjusted[position] = min(Fraction(1), running)
    return tuple(map(float, adjusted)), tuple(value <= cutoff for value in adjusted)


def _holm(rows: tuple[sqlite3.Row, ...], alpha: Decimal) -> set[str]:
    """Apply the step-down rule over the entire preregistered arm family."""
    if not rows:
        return set()
    _, flags = holm_bonferroni(
        (row["p_value"] if row["state"] == "SCORED" else 1.0 for row in rows), alpha,
    )
    return {row["arm_id"] for row, flag in zip(rows, flags, strict=True) if flag and row["state"] == "SCORED"}


def verify_private_sqlite_files(path: Path) -> None:
    """Reject symlinks, foreign owners, or group/world permissions on vault files."""
    resolved = path.absolute()
    uid = os.getuid()
    for candidate in (resolved, Path(f"{resolved}-wal"), Path(f"{resolved}-shm")):
        try:
            info = os.lstat(candidate)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise PermissionError(f"The vault ledger file {candidate.name} must not be a symlink")
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError(f"The vault ledger file {candidate.name} must be a regular file")
        if info.st_uid != uid or (info.st_mode & 0o077) != 0:
            raise PermissionError("The vault ledger requires owner-only 0600 file permissions")


class AlphaSpendingLedger:
    """Durably keep physical split assignments, embargoed outcomes and consumed tickets."""

    def __init__(self, path: str | Path, family_id: str) -> None:
        if not family_id:
            raise ValueError("A preregistered statistical family is required")
        self._path = Path(path).absolute()
        verify_private_sqlite_files(self._path)
        mode = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(self._path, mode, 0o600)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
                raise PermissionError("The vault ledger requires private file permissions")
        finally:
            os.close(descriptor)
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)
        verify_private_sqlite_files(self._path)
        with self._transaction() as db:
            row = db.execute("SELECT id FROM family").fetchone()
            if row is None:
                db.execute("INSERT INTO family VALUES (?)", (family_id,))
            elif row["id"] != family_id:
                raise ValueError("Ledger is already bound to another statistical family")
        self._family_id = family_id

    @property
    def family_id(self) -> str:
        return self._family_id

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        verify_private_sqlite_files(self._path)
        db = sqlite3.connect(self._path, isolation_level=None, timeout=20)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            yield db
        finally:
            db.close()

    @contextmanager
    def _transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with db:
                yield db

    def register_release(self, release: DatasetRelease, kind: str, member_ids: Iterable[str]) -> None:
        """Register trusted manifest membership using stable sample or overlap-group identities."""
        members = _identities(member_ids)
        if kind not in {"development", "confirmatory", "lockbox"} or (
            not release.release_id or not _digest(release.content_sha256) or not release.split_manifest_ref
        ):
            raise ValueError("Expected a physical release with a content digest and split manifest")
        manifest = content_digest((release, kind, members))
        try:
            with self._transaction() as db:
                previous = db.execute(
                    "SELECT manifest_digest FROM releases WHERE id=?", (release.release_id,),
                ).fetchone()
                if previous is not None:
                    if previous["manifest_digest"] != manifest:
                        raise ValueError("Physical release registration changed")
                    return
                if kind != "development" and db.execute("SELECT 1 FROM releases WHERE kind=?", (kind,)).fetchone():
                    raise ValueError("The family already has a designated release for this tier")
                db.execute("INSERT INTO releases VALUES (?, ?, ?, ?)",
                           (release.release_id, release.content_sha256, kind, manifest))
                db.executemany("INSERT INTO members VALUES (?, ?)", ((row, release.release_id) for row in members))
        except sqlite3.IntegrityError:
            raise ValueError("Physical release overlaps a registered dataset") from None

    def open_wave(self, wave_id: str, release_id: str, arm_ids: Iterable[str], member_ids: Iterable[str]) -> Decimal:
        """Freeze arms and a fresh partition before any scoring can be recorded."""
        arms, members = _identities(arm_ids), _identities(member_ids)
        if not wave_id:
            raise ValueError("Wave ID is required")
        binding = content_digest((self._family_id, wave_id, release_id, arms, members))
        with self._transaction() as db:
            existing = db.execute("SELECT number, manifest_digest FROM waves WHERE id=?", (wave_id,)).fetchone()
            if existing is not None:
                if existing["manifest_digest"] != binding:
                    raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Wave enrollment changed")
                return SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT[existing["number"] - 1]
            if db.execute("SELECT 1 FROM waves WHERE published=0").fetchone():
                raise ProtocolError(ErrorCode.EMBARGO_ACTIVE, "A confirmatory wave is still embargoed")
            if db.execute("SELECT 1 FROM lockbox").fetchone():
                raise ProtocolError(
                    ErrorCode.LOCKBOX_EXHAUSTED, "Confirmatory enrollment closed with the final lockbox",
                )
            number = db.execute("SELECT count(*) FROM waves").fetchone()[0] + 1
            if number > len(SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT):
                raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Confirmatory alpha is exhausted")
            release = db.execute("SELECT kind FROM releases WHERE id=?", (release_id,)).fetchone()
            if release is None or release["kind"] != "confirmatory" or not db.execute(
                "SELECT 1 FROM releases WHERE kind='development'",
            ).fetchone():
                raise ValueError("Register disjoint development and confirmatory releases before scoring")
            db.execute("INSERT INTO waves (id, number, release_id, manifest_digest) VALUES (?, ?, ?, ?)",
                       (wave_id, number, release_id, binding))
            try:
                inserted = db.executemany(
                    "INSERT INTO wave_members SELECT id, ? FROM members WHERE id=? AND release_id=?",
                    ((wave_id, member, release_id) for member in members),
                )
            except sqlite3.IntegrityError:
                raise ValueError("Wave partition overlaps an earlier wave") from None
            if inserted.rowcount != len(members):
                raise ValueError("Wave partition contains members outside the declared release")
            db.executemany(
                "INSERT INTO slots (wave_id, arm_id, state) VALUES (?, ?, 'PENDING')",
                ((wave_id, arm) for arm in arms),
            )
            return SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT[number - 1]

    def _update_slot(self, wave_id: str, arm_id: str, state: str, result: SealedScore | None) -> None:
        score, p = _score_values(result)
        with self._transaction() as db:
            row = db.execute("SELECT * FROM slots WHERE wave_id=? AND arm_id=?", (wave_id, arm_id)).fetchone()
            if row is None:
                raise ValueError("Arm was not preregistered")
            if row["state"] == state and (state == "INVALIDATED" or (row["score"], row["p_value"]) == (score, p)):
                return
            if row["state"] != "PENDING" and state != "INVALIDATED":
                raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Arm is already settled")
            if state == "INVALIDATED":
                db.execute("UPDATE slots SET state=? WHERE wave_id=? AND arm_id=?", (state, wave_id, arm_id))
            else:
                db.execute("UPDATE slots SET state=?, score=?, p_value=? WHERE wave_id=? AND arm_id=?",
                           (state, score, p, wave_id, arm_id))
            wave = db.execute("SELECT number, published FROM waves WHERE id=?", (wave_id,)).fetchone()
            if not wave["published"]:
                rows = tuple(db.execute("SELECT * FROM slots WHERE wave_id=?", (wave_id,)))
                if all(slot["state"] != "PENDING" for slot in rows):
                    alpha = SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT[wave["number"] - 1]
                    rejected = _holm(rows, alpha)
                    db.executemany("UPDATE slots SET rejected=1 WHERE wave_id=? AND arm_id=?",
                                   ((wave_id, arm) for arm in sorted(rejected)))
                    db.execute("UPDATE waves SET published=1 WHERE id=?", (wave_id,))

    def settle_slot(self, wave_id: str, arm_id: str, result: SealedScore | None) -> None:
        """Record judge output. A failed scorer contributes no rejection."""
        if result is not None and not isinstance(result, SealedScore):
            raise ValueError("Expected a sealed score or a failed scoring attempt")
        self._update_slot(wave_id, arm_id, "SCORED" if result is not None else "FAILED", result)

    def retract_slot(self, wave_id: str, arm_id: str) -> None:
        self._update_slot(wave_id, arm_id, "INVALIDATED", None)

    def wave_view(self, wave_id: str) -> PublicInference:
        """Return the same embargoed object until every slot has settled."""
        with self._transaction(write=False) as db:
            wave = db.execute("SELECT number, published FROM waves WHERE id=?", (wave_id,)).fetchone()
            if wave is None:
                raise KeyError(wave_id)
            if not wave["published"]:
                return PublicInference("EMBARGOED")
            alpha = SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT[wave["number"] - 1]
            rows = tuple(db.execute("SELECT * FROM slots WHERE wave_id=? ORDER BY arm_id", (wave_id,)))
        return PublicInference("RELEASED", tuple(
            PublicSlot(row["arm_id"], "SCORED", row["score"], row["p_value"], bool(row["rejected"]))
            if row["state"] == "SCORED" else PublicSlot(row["arm_id"], row["state"])
            for row in rows
        ), str(alpha))

    def published_budget(self) -> PublishedBudget:
        with self._transaction(write=False) as db:
            waves = tuple(db.execute("SELECT number FROM waves WHERE published=1 ORDER BY number"))
            consumed = db.execute("SELECT 1 FROM lockbox WHERE state<>'PRE_READ_BURNED'").fetchone() is not None
        return PublishedBudget(
            sum((SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT[row["number"] - 1] for row in waves), Decimal("0.000")),
            LOCKBOX_ALPHA if consumed else Decimal("0.000"),
        )

    def release_for_digest(self, content_sha256: str) -> tuple[str, str] | None:
        """Resolve a registered physical release ID and tier kind by its content SHA-256."""
        with self._transaction(write=False) as db:
            row = db.execute("SELECT id, kind FROM releases WHERE content_digest=?", (content_sha256,)).fetchone()
        return (str(row["id"]), str(row["kind"])) if row is not None else None

    def wave_enrollment(self, release_id: str, *, wave_id: str | None = None) -> tuple[str, int, tuple[str, ...]]:
        """Return the preregistered wave ID, number, and sorted arms for a confirmatory release."""
        with self._transaction(write=False) as db:
            if wave_id is not None:
                wave = db.execute(
                    "SELECT id, number FROM waves WHERE id=? AND release_id=?", (wave_id, release_id),
                ).fetchone()
            else:
                wave = db.execute(
                    "SELECT id, number FROM waves WHERE release_id=? AND published=0 ORDER BY number DESC LIMIT 1",
                    (release_id,),
                ).fetchone()
            if wave is None:
                raise ProtocolError(
                    ErrorCode.ADMISSION_REFUSED, "No matching preregistered confirmatory wave is open in the ledger",
                )
            arms = tuple(
                str(row["arm_id"])
                for row in db.execute("SELECT arm_id FROM slots WHERE wave_id=? ORDER BY arm_id", (wave["id"],))
            )
        return str(wave["id"]), int(wave["number"]), arms

    def validate_lockbox_ready(self, release_id: str) -> None:
        """Verify that a fresh disjoint lockbox release is registered and unspent."""
        with self._transaction(write=False) as db:
            if db.execute("SELECT 1 FROM lockbox").fetchone():
                raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "The one-shot ticket has been consumed")
            release = db.execute("SELECT kind FROM releases WHERE id=?", (release_id,)).fetchone()
            if release is None or release["kind"] != "lockbox" or not db.execute(
                "SELECT 1 FROM releases WHERE kind='development'",
            ).fetchone():
                raise ValueError("Register a fresh, disjoint lockbox and development release before scoring")
            if db.execute("SELECT 1 FROM waves WHERE published=0").fetchone():
                raise ProtocolError(ErrorCode.EMBARGO_ACTIVE, "A confirmatory wave is still embargoed")

    def begin_lockbox_burn(self, release_id: str, arm_id: str) -> None:
        """Atomically commit the irreversible pre-read lockbox ticket burn."""
        if not arm_id:
            raise ValueError("Lockbox arm ID is required")
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM lockbox").fetchone():
                raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "The one-shot ticket has been consumed")
            release = db.execute("SELECT kind FROM releases WHERE id=?", (release_id,)).fetchone()
            if release is None or release["kind"] != "lockbox" or not db.execute(
                "SELECT 1 FROM releases WHERE kind='development'",
            ).fetchone():
                raise ValueError("Register a fresh, disjoint lockbox and development release before scoring")
            if db.execute("SELECT 1 FROM waves WHERE published=0").fetchone():
                raise ProtocolError(ErrorCode.EMBARGO_ACTIVE, "A confirmatory wave is still embargoed")
            db.execute("INSERT INTO lockbox VALUES (1, ?, ?, 'PRE_READ_BURNED', NULL, NULL)", (release_id, arm_id))

    def require_lockbox(self, release_id: str, arm_id: str, result: SealedScore) -> None:
        with self._transaction(write=False) as db:
            row = db.execute("SELECT state,score,p_value FROM lockbox WHERE release_id=? AND arm_id=?",
                             (release_id, arm_id)).fetchone()
            if not row or (row["state"] != "PRE_READ_BURNED"
                           and tuple(row) != ("SCORED", result.score, result.p_value)):
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Statistical lockbox differs from stored result")

    def require_spent_lockbox(self, release_id: str, arm_id: str) -> None:
        with self._transaction(write=False) as db:
            row = db.execute(
                "SELECT state FROM lockbox WHERE release_id=? AND arm_id=?",
                (release_id, arm_id),
            ).fetchone()
        if row is None or row["state"] not in {"PRE_READ_BURNED", "OUTCOME_UNKNOWN"}:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Statistical lockbox identity differs")

    def finish_lockbox_burn(self, result: SealedScore | None) -> PublicInference:
        """Settle a pre-burned lockbox ticket with a verified score or OUTCOME_UNKNOWN."""
        if result is not None and not isinstance(result, SealedScore):
            raise ValueError("Expected a sealed score")
        self._finish_lockbox("SCORED" if result is not None else "OUTCOME_UNKNOWN", result)
        return self.lockbox_view()

    def invalidate_unburned_or_burned_lockbox(self, release_id: str, arm_id: str) -> None:
        """Permanently invalidate the one-shot lockbox slot without refunding its ticket."""
        with self._transaction() as db:
            existing = db.execute("SELECT release_id, arm_id FROM lockbox").fetchone()
            if existing is not None and tuple(existing) != (release_id, arm_id):
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Lockbox invalidation identity differs")
            if existing is None:
                release = db.execute("SELECT kind FROM releases WHERE id=?", (release_id,)).fetchone()
                if release is None or release["kind"] != "lockbox":
                    raise ValueError("Register a fresh lockbox release before invalidation")
                db.execute("INSERT INTO lockbox VALUES (1, ?, ?, 'INVALIDATED', NULL, NULL)", (release_id, arm_id))
            else:
                db.execute("UPDATE lockbox SET state='INVALIDATED', score=NULL, p_value=NULL")

    def score_lockbox(self, release_id: str, arm_id: str, scorer: Callable[[], SealedScore]) -> PublicInference:
        """Commit the one-shot ticket burn before calling any plaintext reader."""
        self.begin_lockbox_burn(release_id, arm_id)
        try:
            result = scorer()
            if not isinstance(result, SealedScore):
                raise ValueError("Expected a sealed score")
        except Exception:  # noqa: BLE001 — Every post-burn reader failure burns the ticket and has one public outcome.
            return self.finish_lockbox_burn(None)
        return self.finish_lockbox_burn(result)

    def _finish_lockbox(self, state: str, result: SealedScore | None) -> None:
        score, p = _score_values(result)
        with self._transaction() as db:
            changed = db.execute(
                "UPDATE lockbox SET state=?, score=?, p_value=? WHERE state='PRE_READ_BURNED'", (state, score, p),
            ).rowcount
            if not changed and not db.execute(
                "SELECT 1 FROM lockbox WHERE state=? AND score IS ? AND p_value IS ?", (state, score, p),
            ).fetchone():
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Lockbox was not burned or was already settled")

    def retract_lockbox(self) -> None:
        with self._transaction() as db:
            cursor = db.execute("UPDATE lockbox SET state='INVALIDATED'")
            if cursor.rowcount != 1:
                raise ValueError("No lockbox ticket has been consumed")

    def lockbox_view(self) -> PublicInference:
        with self._transaction(write=False) as db:
            row = db.execute("SELECT * FROM lockbox WHERE state<>'PRE_READ_BURNED'").fetchone()
        if row is None:
            return PublicInference("SEALED")
        score, p = (row["score"], row["p_value"]) if row["state"] == "SCORED" else (None, None)
        rejected = Decimal(str(p)) <= LOCKBOX_ALPHA if p is not None else None
        slot = PublicSlot(row["arm_id"], row["state"], score, p, rejected)
        return PublicInference("RELEASED", (slot,), str(LOCKBOX_ALPHA))
