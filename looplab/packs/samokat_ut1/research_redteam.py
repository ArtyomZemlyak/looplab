"""Two independent review rounds, each followed by one Carbon arbitration."""

from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import monotonic
from urllib.parse import urlsplit

from looplab.core.ports import WaveExecutor
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

CRON = "0 */8 * * *"
PANEL = ("redteam_code", "redteam_research", "redteam_plan", "redteam_kimi")
ARBITER = "carbon_arbiter"
DEFAULT_MODELS = dict.fromkeys(PANEL[:3], ("codex", "gpt-6.2-sol", "xhigh")) | {
    "redteam_kimi": ("kimi", "k3.1-pro", "high"),
}


def cycle_id(namespace: str, study: str, scheduled_utc: datetime) -> str:
    if scheduled_utc.tzinfo is None:
        raise ValueError("A cycle requires a UTC slot")
    slot = scheduled_utc.astimezone(timezone.utc)
    if slot.hour % 8 or slot.minute or slot.second or slot.microsecond:
        raise ValueError("A cycle must start at an eight-hour UTC boundary")
    return d.content_digest((namespace, study, slot))


@dataclass(frozen=True, slots=True)
class Role:
    provider: str
    model: str
    reasoning: str
    launcher_digest: str


@dataclass(frozen=True, slots=True)
class RoleArtifact:
    role: str
    ref: d.ArtifactRef
    session: str
    input_digest: str
    size_bytes: int


class RedTeam:
    def __init__(
        self, waves: WaveExecutor, roles: Mapping[str, Role], *,
        wait: Callable[[d.WaveRef, float], d.WaveReceipt],
        verify: Callable[[d.AgentObservation, Role], Mapping],
        archive: Callable[[tuple[RoleArtifact, ...]], d.ArtifactRef],
    ) -> None:
        if set(roles) != {*PANEL, ARBITER} or any(not item.launcher_digest for item in roles.values()):
            raise ValueError("Configure all five exact launcher profiles")
        for role, expected in DEFAULT_MODELS.items():
            current = roles[role]
            if (current.provider, current.model, current.reasoning) != expected:
                raise ValueError(f"Unexpected launcher profile for {role}")
        if roles[ARBITER].reasoning.lower() != "high" or not roles[ARBITER].model:
            raise ValueError("Configure the actual Carbon 4 High model identifier")
        self.waves, self.roles, self.wait, self.verify, self.archive = waves, dict(roles), wait, verify, archive

    def _wave(
        self, cycle: str, number: int, names: tuple[str, ...], inputs: d.JSONMap,
        claim: d.ClaimToken, *, deadline: float, timeout_s: float, budget_usd: float,
    ) -> tuple[RoleArtifact, ...]:
        identity = d.content_digest((cycle, number, names))
        digest = d.content_digest(inputs)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Red-Team cycle deadline elapsed")
        context = {"cycle_id": cycle, "round": number, "input_digest": digest, "accelerator_count": 0}
        invocations = tuple(d.AgentInvocation(
            d.TaskEnvelope(claim.obligation_id, digest, inputs["protocol_rev"], "samokat-review/v2",
                           {**inputs, **context, "role": name, "reasoning": self.roles[name].reasoning,
                            "launcher_digest": self.roles[name].launcher_digest,
                            "prompt": prompt(name) + "\nFrozen inputs:\n" +
                            d.canonical_json({**inputs, **context, "role": name}).decode()}),
            self.roles[name].provider, self.roles[name].model, claim, timeout_s, budget_usd / len(names),
        ) for name in names)
        reference = self.waves.dispatch(d.WaveOrder(identity, invocations, len(names)), d.ActionKey(identity))
        outcome = self.wait(reference, remaining)
        if (outcome.wave != reference or outcome.state != "SUCCEEDED" or not outcome.manifest_ref
            or len(outcome.observations) != len(names)):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The review wave requires backfill")
        results = {}
        for name, observation in zip(names, outcome.observations, strict=True):
            if not observation.evidence_ref:
                raise ValueError("Wave roles or evidence are incomplete")
            role = self.roles[name]
            row = self.verify(observation, role)
            if (observation.state != "SUCCEEDED" or row.get("input_digest") != digest or row.get("role") != name
                or row.get("provider") != role.provider or row.get("model") != role.model
                or row.get("launcher_digest") != role.launcher_digest or row.get("reasoning") != role.reasoning
                or row.get("accelerator_count") != 0 or row.get("devices_isolated") is not True
                or not row.get("session") or not isinstance(row.get("ref"), d.ArtifactRef)
                or type(row.get("size_bytes")) is not int or row["size_bytes"] <= 0):
                raise ValueError(f"Unverified launch or artifact for {name}")
            results[name] = RoleArtifact(name, row["ref"], row["session"], digest, row["size_bytes"])
        if len({item.session for item in results.values()}) != len(names):
            raise ValueError("Review slots require independent sessions")
        return tuple(results[name] for name in names)

    def run(
        self, cycle: str, frozen: d.JSONMap, claim: d.ClaimToken, *, timeout_s: float, budget_usd: float,
    ) -> d.ArtifactRef:
        if not cycle or not 0 < timeout_s <= 8 * 3600 or not 0 <= budget_usd < float("inf"):
            raise ValueError("Freeze a finite eight-hour cycle envelope")
        if not all(frozen.get(key) for key in ("protocol_rev", "input_hashes", "registry_heads", "evidence_refs")):
            raise ValueError("Review requires frozen evidence, input hashes, revision and registry heads")
        deadline = monotonic() + timeout_s
        bounds = {"deadline": deadline, "timeout_s": timeout_s / 4, "budget_usd": budget_usd / 4}
        inputs = {**frozen, "previous_arbitration": None}
        artifacts: tuple[RoleArtifact, ...] = ()
        for number in (1, 2):
            review = self._wave(cycle, number, PANEL, inputs, claim, **bounds)
            arbitration = self._wave(cycle, number, (ARBITER,), {**inputs, "accepted_reviews": review}, claim, **bounds)
            artifacts += review + arbitration
            if len({item.session for item in artifacts}) != len(artifacts):
                raise ValueError("A new review slot reused an earlier session")
            inputs = {**frozen, "previous_arbitration": arbitration[0].ref}
        return self.archive(artifacts)


def prompt(role: str) -> str:
    if role not in {*PANEL, ARBITER, "executor", "confluence_publisher", "deep_researcher"}:
        raise ValueError("Unknown prompt role")
    root = Path(__file__).parent
    skill = (root / "skills" / f"{role}.md").read_text(encoding="utf-8").split("---", 2)[-1].strip()
    return skill + "\n\n" + (root / "prompts" / f"{role}.md").read_text(encoding="utf-8")


def _source_metadata(row: Mapping) -> bool:
    try:
        url = urlsplit(row.get("url", ""))
    except (ValueError, TypeError, AttributeError):
        return False
    digest = row.get("material_sha256")
    return (
        row.get("status") == "VERIFIED_PRIMARY" and url.scheme == "https" and bool(url.hostname)
        and not url.username and not url.password and isinstance(digest, str)
        and len(digest) == 64 and not set(digest) - set("0123456789abcdef")
        and all(row.get(field) for field in ("primary_id", "version", "retrieved_utc", "locator",
                                            "claim", "comparator", "transfer_limits", "query"))
    )


def verify_source(row: Mapping, material: bytes) -> bool:
    return _source_metadata(row) and bool(material) and sha256(material).hexdigest() == row["material_sha256"]


def overlaps(
    candidate: Mapping, active: Sequence[Mapping], *, decide: Callable[[Mapping, Mapping], str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Compare exact fingerprints before asking for a scoped mechanism determination."""
    confirmed, unresolved = [], []
    for entry in active:
        if entry["scope"] not in {"global", candidate["scope"]}:
            continue
        same = bool(entry.get("fingerprint")) and entry["fingerprint"] == candidate["fingerprint"]
        verdict = "overlap" if same else decide(candidate, entry)
        if verdict == "overlap":
            confirmed.append(entry["id"])
        elif verdict != "distinct":
            unresolved.append(entry["id"])
    return tuple(confirmed), tuple(unresolved)


def deep_research(
    candidates: Sequence[Mapping], *, active: Sequence[Mapping],
    fetch: Callable[[Mapping], bytes], decide: Callable[[Mapping, Mapping], str],
) -> tuple[Mapping, ...]:
    return tuple(candidate for candidate in candidates if candidate.get("sources")
                 and all(_source_metadata(row) and verify_source(row, fetch(row)) for row in candidate["sources"])
                 and overlaps(candidate, active, decide=decide) == ((), ()))


def literature_runner(
    candidates: Callable[[d.TaskEnvelope], Sequence[Mapping]], *, active: Callable[[d.TaskEnvelope], Sequence[Mapping]],
    fetch: Callable[[Mapping], bytes], decide: Callable[[Mapping, Mapping], str],
    store: Callable[[bytes, str], d.ArtifactRef],
) -> Callable[[d.TaskEnvelope], d.AcceptanceReceipt]:
    def run(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        if envelope.protocol_rev == 0:
            return d.AcceptanceReceipt(envelope.context.get("selftest") == "positive", "literature-fixture")
        accepted = deep_research(candidates(envelope), active=active(envelope), fetch=fetch, decide=decide)
        document = d.canonical_json({"input_digest": envelope.input_digest, "accepted": accepted})
        ref = store(document, envelope.context["namespace_id"])
        if ref.sha256 != sha256(document).hexdigest():
            return d.AcceptanceReceipt(False, retryable=True, reason="Literature receipt differs from stored bytes")
        return d.AcceptanceReceipt(True, ref.sha256)
    return run


def archive_wave(
    members: tuple[RoleArtifact, ...], *, read: Callable[[d.ArtifactRef], bytes],
    write: Callable[[bytes], d.ArtifactRef], durable: Callable[[d.ArtifactRef], bool],
) -> d.ArtifactRef:
    """Verify all role bytes and the archive manifest before accepting a cycle."""
    if tuple(item.role for item in members) != (PANEL + (ARBITER,)) * 2:
        raise ValueError("Two complete review and arbitration waves are required")
    for item in members:
        raw = read(item.ref)
        if (sha256(raw).hexdigest() != item.ref.sha256 or item.size_bytes != len(raw) or not durable(item.ref)):
            raise ValueError("Review artifact is unverified or lacks durable custody")
    manifest = d.canonical_json(members)
    archive = write(manifest)
    if read(archive) != manifest or sha256(manifest).hexdigest() != archive.sha256 or not durable(archive):
        raise ValueError("Archive manifest readback failed")
    return archive


class ReviewQueue:
    """Persist UTC-slot inputs and offer at most one active review per study."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS reviews (
                    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, study TEXT NOT NULL,
                    slot INTEGER NOT NULL, snapshot BLOB NOT NULL, state TEXT NOT NULL, archive TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS review_active ON reviews(namespace, study) WHERE state = 'ACTIVE';
            """)

    def offer(self, envelope: d.TaskEnvelope, snapshot: d.JSONMap) -> d.AcceptanceReceipt:
        context = envelope.context
        if envelope.protocol_rev == 0:
            return d.AcceptanceReceipt(context.get("selftest") == "positive", "queue-fixture")
        namespace, study = context["namespace_id"], context["study_id"]
        window = context.get("window", context.get("inputs", {}).get("window"))
        if type(window) is not int:
            return d.AcceptanceReceipt(False, reason="Review requires an eight-hour UTC window")
        try:
            scheduled = datetime.fromtimestamp(window * 60, timezone.utc)
            identity = cycle_id(namespace, study, scheduled)
        except (ValueError, OverflowError, OSError):
            return d.AcceptanceReceipt(False, reason="Review requires an eight-hour UTC window")
        data = d.canonical_json({**snapshot, "protocol_rev": envelope.protocol_rev})
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT id FROM reviews WHERE id = ?", (identity,)).fetchone():
                return d.AcceptanceReceipt(True, identity)
            latest = db.execute(
                "SELECT max(slot) FROM reviews WHERE namespace = ? AND study = ?", (namespace, study),
            ).fetchone()[0]
            if latest is not None and latest > window:
                status = "COALESCED"
            else:
                status = "PENDING"
                db.execute("""
                    UPDATE reviews SET state = 'COALESCED'
                    WHERE namespace = ? AND study = ? AND state = 'PENDING'
                """, (namespace, study))
            db.execute("INSERT INTO reviews VALUES (?, ?, ?, ?, ?, ?, NULL)",
                       (identity, namespace, study, window, data, status))
        return d.AcceptanceReceipt(True, identity)

    def runner(self, freeze: Callable[[d.TaskEnvelope], d.JSONMap]) -> Callable[[d.TaskEnvelope], d.AcceptanceReceipt]:
        """Bind the owner snapshot builder to native cron and manual TaskEnvelopes."""
        def enqueue(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
            if envelope.protocol_rev == 0:
                return self.offer(envelope, {})
            snapshot = freeze(envelope)
            if not all(snapshot.get(key) for key in ("input_hashes", "registry_heads", "evidence_refs")):
                return d.AcceptanceReceipt(False, retryable=True, reason="Frozen review evidence is unavailable")
            return self.offer(envelope, snapshot)
        return enqueue

    def claim(self, namespace: str, study: str) -> tuple[str, d.JSONMap] | None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM reviews WHERE namespace = ? AND study = ? AND state = 'ACTIVE'",
                          (namespace, study)).fetchone():
                return None
            row = db.execute("""
                SELECT id, snapshot FROM reviews WHERE namespace = ? AND study = ? AND state = 'PENDING'
                ORDER BY slot DESC LIMIT 1
            """, (namespace, study)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE reviews SET state = 'ACTIVE' WHERE id = ?", (row[0],))
            return row[0], json.loads(row[1])

    def record(self, cycle: str, archive: d.ArtifactRef | None) -> None:
        """A missing archive requires backfill. Do not start a second worker on an UNKNOWN slot."""
        status, digest = ("ARCHIVED", archive.sha256) if archive else ("NEEDS_BACKFILL", None)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state, archive FROM reviews WHERE id = ?", (cycle,)).fetchone()
            if row == (status, digest):
                return
            if row is None or row[0] != "ACTIVE":
                raise ValueError("The cycle is not claimed or the archived result differs")
            db.execute("UPDATE reviews SET state = ?, archive = ? WHERE id = ?", (status, digest, cycle))
