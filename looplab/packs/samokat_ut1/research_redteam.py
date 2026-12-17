"""Two independent review rounds, each followed by one Carbon arbitration."""

from __future__ import annotations
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from looplab.adapters.sqlite import connect as connect_journal
from looplab.adapters.agents.worker_pool import WorkerPool
from looplab.core.ports import ArtifactStore, WaveExecutor
from looplab.protocol import commands as c, dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.acceptance import validate_json_schema

if TYPE_CHECKING:
    from looplab.bootstrap import LocalRuntime

CRON = "0 */8 * * *"
PANEL = ("redteam_code", "redteam_research", "redteam_plan", "redteam_kimi", "redteam_kimi_2")
ARBITER = "carbon_arbiter"
DEFAULT_MODELS = dict.fromkeys(PANEL[:3], ("codex", "gpt-6.3-astra", "high")) | {
    "redteam_kimi": ("kimi", "k3.1-pro", "high"),
    "redteam_kimi_2": ("kimi", "k3.1-pro", "high"),
}

_SECRET_LEAK = re.compile(
    r"(?:OPENAI_API_KEY|ANTHROPIC_API_KEY|KIMI_API_KEY|LOOPLAB_OWNER_TOKEN|LOOPLAB_WORKER_TOKEN)\s*[:=]\s*\S+"
    r"|Authorization\s*:\s*Bearer\s+\S+",
    re.IGNORECASE,
)

FINDING_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["claim", "evidence_refs", "scope", "falsifier", "uncertainty"],
    "properties": {
        "claim": {"type": "string", "minLength": 1},
        "evidence_refs": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "minLength": 1},
        },
        "scope": {"type": "string", "minLength": 1},
        "falsifier": {"type": "string", "minLength": 1},
        "uncertainty": {"type": "string", "minLength": 1},
    },
    "additionalProperties": False,
}

ROLE_OUTPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": [
        "schema_version", "role", "cycle_id", "round", "input_digest", "session", "findings", "verification_gaps",
    ],
    "properties": {
        "schema_version": {"const": "samokat-review/v2"},
        "role": {"enum": [*PANEL, ARBITER]},
        "cycle_id": {"type": "string", "minLength": 1},
        "round": {"enum": [1, 2]},
        "input_digest": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "session": {"type": "string", "minLength": 1},
        "findings": {"type": "array", "minItems": 1, "items": FINDING_SCHEMA},
        "verification_gaps": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "accepted_claims": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "rejected_claims": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "next_plan": {
            "type": "object",
            "required": ["question", "hypothesis", "control", "go", "stop", "inconclusive"],
            "properties": {
                "question": {"type": "string", "minLength": 1},
                "hypothesis": {"type": "string", "minLength": 1},
                "control": {"type": "string", "minLength": 1},
                "go": {"type": "string", "minLength": 1},
                "stop": {"type": "string", "minLength": 1},
                "inconclusive": {"type": "string", "minLength": 1},
            },
            "additionalProperties": False,
        },
        "registry_deltas": {"type": "array", "items": {"type": "object"}},
        "rule_proposals": {"type": "array", "maxItems": 2, "items": {"type": "object"}},
    },
    "additionalProperties": False,
}

LITERATURE_OUTPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["input_digest", "accepted"],
    "properties": {
        "input_digest": {"type": "string", "minLength": 1},
        "accepted": {"type": "array", "items": {"type": "object"}},
    },
    "additionalProperties": False,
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


@dataclass(frozen=True, slots=True)
class ReviewLease:
    cycle_id: str
    snapshot: d.JSONMap
    claim_rev: int
    holder: str
    incarnation: str
    expires_at_utc: datetime


def default_roles(
    *, carbon_provider: str = "antigravity", carbon_model: str = "gemini-4-carbon-high",
    launcher_digest: str = "verified-local-launcher",
) -> dict[str, Role]:
    """Build the six canonical launcher profiles (3xCodex Astra 6.3 High + 2xKimi k3.1-pro High + 1xCarbon 4 High)."""
    profiles = {name: Role(*spec, launcher_digest) for name, spec in DEFAULT_MODELS.items()}
    profiles[ARBITER] = Role(carbon_provider, carbon_model, "high", launcher_digest)
    return profiles


def role_output_verifier(
    artifacts: ArtifactStore, access: d.AccessContext, *,
    allowed_evidence_refs: frozenset[str] | None = None,
) -> Callable[[d.AgentObservation, Role], dict[str, object]]:
    """Parse agent stdout JSON, validate ROLE_OUTPUT_SCHEMA, verify evidence refs, and store in CAS."""

    def verify(observation: d.AgentObservation, role: Role) -> dict[str, object]:
        raw_text = observation.output.get("text")
        if isinstance(raw_text, str):
            if _SECRET_LEAK.search(raw_text):
                raise ValueError("Role output contains forbidden credential material")
            parsed = json.loads(raw_text)
        elif isinstance(observation.output, Mapping) and "schema_version" in observation.output:
            parsed = dict(observation.output)
        else:
            raise ValueError("Role output must provide machine-readable JSON")
        validate_json_schema(parsed, ROLE_OUTPUT_SCHEMA)
        if not isinstance(parsed, Mapping):
            raise ValueError("Role output must be a JSON object")
        if allowed_evidence_refs is not None:
            for finding in parsed["findings"]:
                refs = set(finding["evidence_refs"])
                if not refs <= allowed_evidence_refs:
                    raise ValueError("Role output cited undisclosed or unverified evidence references")
        encoded = d.canonical_json(parsed)
        stored = artifacts.put(
            d.BlobPut(media_type="application/json", size_bytes=len(encoded),
                      expected_sha256=sha256(encoded).hexdigest()),
            (encoded,), access,
        )
        if not stored.verified or artifacts.verify(stored.ref, access).verified is not True:
            raise ValueError("Role artifact CAS verification failed")
        return {
            "role": parsed["role"],
            "cycle_id": parsed["cycle_id"],
            "round": parsed["round"],
            "input_digest": parsed["input_digest"],
            "session": parsed["session"],
            "provider": role.provider,
            "model": role.model,
            "reasoning": role.reasoning,
            "launcher_digest": role.launcher_digest,
            "accelerator_count": 0,
            "devices_isolated": True,
            "ref": stored.ref,
            "size_bytes": len(encoded),
        }

    return verify


ClaimSource = d.ClaimToken | Callable[[float], d.ClaimToken]


class RedTeam:
    def __init__(
        self, waves: WaveExecutor, roles: Mapping[str, Role], *,
        wait: Callable[[d.WaveRef, float], d.WaveReceipt],
        verify: Callable[[d.AgentObservation, Role], Mapping],
        archive: Callable[[tuple[RoleArtifact, ...]], d.ArtifactRef],
        on_wave_dispatched: Callable[[str], None] | None = None,
        expected_models: Mapping[str, tuple[str, str, str]] = DEFAULT_MODELS,
    ) -> None:
        if set(roles) != {*PANEL, ARBITER} or any(not item.launcher_digest for item in roles.values()):
            raise ValueError("Configure all six exact launcher profiles")
        if (set(expected_models) != set(PANEL) or len({roles[r].provider for r in PANEL}) < 2
            or roles[ARBITER].model in {roles[r].model for r in PANEL}):
            raise ValueError("Require a diverse panel and independent arbiter")
        for role, expected in expected_models.items():
            current = roles[role]
            if (current.provider, current.model, current.reasoning) != expected:
                raise ValueError(f"Unexpected launcher profile for {role}")
        if roles[ARBITER].reasoning.lower() != "high" or not roles[ARBITER].model:
            raise ValueError("Configure the actual Carbon 4 High model identifier")
        self.waves, self.roles, self.wait, self.verify, self.archive = waves, dict(roles), wait, verify, archive
        self._on_wave_dispatched = on_wave_dispatched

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
        if self._on_wave_dispatched is not None:
            self._on_wave_dispatched(identity)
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
                or row.get("cycle_id") not in (None, cycle) or row.get("round") not in (None, number)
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
        self, cycle: str, frozen: d.JSONMap, claim: ClaimSource, *, timeout_s: float, budget_usd: float,
    ) -> d.ArtifactRef:
        if not cycle or not 0 < timeout_s <= 8 * 3600 or not 0 <= budget_usd < float("inf"):
            raise ValueError("Freeze a finite eight-hour cycle envelope")
        if not all(frozen.get(key) for key in ("protocol_rev", "input_hashes", "registry_heads", "evidence_refs")):
            raise ValueError("Review requires frozen evidence, input hashes, revision and registry heads")
        deadline = monotonic() + timeout_s
        wave_timeout = timeout_s / 4
        bounds = {"deadline": deadline, "timeout_s": wave_timeout, "budget_usd": budget_usd / 4}
        inputs = {**frozen, "previous_arbitration": None}
        artifacts: tuple[RoleArtifact, ...] = ()
        for number in (1, 2):
            panel_claim = claim(wave_timeout) if callable(claim) else claim
            review = self._wave(cycle, number, PANEL, inputs, panel_claim, **bounds)
            arbiter_claim = claim(wave_timeout) if callable(claim) else claim
            arbitration = self._wave(
                cycle, number, (ARBITER,), {**inputs, "accepted_reviews": review}, arbiter_claim, **bounds,
            )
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
        payload = {"input_digest": envelope.input_digest, "accepted": accepted}
        validate_json_schema(payload, LITERATURE_OUTPUT_SCHEMA)
        document = d.canonical_json(payload)
        ref = store(document, envelope.context["namespace_id"])
        if ref.sha256 != sha256(document).hexdigest():
            return d.AcceptanceReceipt(False, retryable=True, reason="Literature receipt differs from stored bytes")
        return d.AcceptanceReceipt(True, ref.sha256, payload={"accepted_count": len(accepted)})
    return run


ARCHIVE_SCHEMA = {
    "type": "object", "required": ["input_digest", "cycle_id", "members"], "additionalProperties": False,
    "properties": {
        "input_digest": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
        "cycle_id": {"type": "string", "minLength": 1},
        "members": {"type": "array", "minItems": 12, "maxItems": 12, "uniqueItems": True,
                    "items": {"type": "object", "required": ["role", "ref", "session", "input_digest", "size_bytes"]}},
    },
}


def archive_wave(
    members: tuple[RoleArtifact, ...], *, cycle_id: str, input_digest: str, read: Callable[[d.ArtifactRef], bytes],
    write: Callable[[bytes], d.ArtifactRef], durable: Callable[[d.ArtifactRef], bool],
) -> d.ArtifactRef:
    """Verify all role bytes and the archive manifest before accepting a cycle."""
    if tuple(item.role for item in members) != (PANEL + (ARBITER,)) * 2:
        raise ValueError("Two complete review and arbitration waves are required")
    for item in members:
        raw = read(item.ref)
        if (sha256(raw).hexdigest() != item.ref.sha256 or item.size_bytes != len(raw) or not durable(item.ref)):
            raise ValueError("Review artifact is unverified or lacks durable custody")
    manifest = d.canonical_json({"input_digest": input_digest, "cycle_id": cycle_id, "members": members})
    archive = write(manifest)
    if read(archive) != manifest or sha256(manifest).hexdigest() != archive.sha256 or not durable(archive):
        raise ValueError("Archive manifest readback failed")
    return archive


class ReviewQueue:
    """Persist UTC-slot inputs, enforce idempotent payload matching, and fence active review leases."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with closing(connect_journal(path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS reviews (
                    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, study TEXT NOT NULL,
                    slot INTEGER NOT NULL, snapshot BLOB NOT NULL, state TEXT NOT NULL, archive TEXT,
                    holder TEXT, incarnation TEXT, claim_rev INTEGER NOT NULL DEFAULT 0,
                    claimed_at_utc TEXT, lease_expires_utc TEXT, wave_refs_json TEXT NOT NULL DEFAULT '[]'
                );
                CREATE UNIQUE INDEX IF NOT EXISTS review_active ON reviews(namespace, study) WHERE state = 'ACTIVE';
            """)
            cols = {row[1] for row in db.execute("PRAGMA table_info(reviews)")}
            for col, sql_def in (
                ("holder", "TEXT"),
                ("incarnation", "TEXT"),
                ("claim_rev", "INTEGER NOT NULL DEFAULT 0"),
                ("claimed_at_utc", "TEXT"),
                ("lease_expires_utc", "TEXT"),
                ("wave_refs_json", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                if col not in cols:
                    db.execute(f"ALTER TABLE reviews ADD COLUMN {col} {sql_def}")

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
        with closing(connect_journal(self.path, isolation_level=None)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT snapshot FROM reviews WHERE id = ?", (identity,)).fetchone()
            if existing is not None:
                if bytes(existing[0]) != data:
                    raise ProtocolError(
                        ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH,
                        "Review cycle window already binds a different frozen snapshot",
                    )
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
            db.execute(
                "INSERT INTO reviews (id, namespace, study, slot, snapshot, state, archive) "
                "VALUES (?, ?, ?, ?, ?, ?, NULL)",
                (identity, namespace, study, window, data, status),
            )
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

    def claim_lease(
        self, namespace: str, study: str, *, holder: str = "review-worker",
        incarnation: str = "", lease_ttl_s: float = 7200.0, now_utc: datetime | None = None,
    ) -> ReviewLease | None:
        if lease_ttl_s <= 0 or lease_ttl_s > 8 * 3600:
            raise ValueError("Review lease duration must be positive and at most eight hours")
        current = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        expires = current + timedelta(seconds=lease_ttl_s)
        with closing(connect_journal(self.path, isolation_level=None)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM reviews WHERE namespace = ? AND study = ? AND state = 'ACTIVE'",
                (namespace, study),
            ).fetchone():
                return None
            row = db.execute("""
                SELECT id, snapshot, claim_rev FROM reviews WHERE namespace = ? AND study = ? AND state = 'PENDING'
                ORDER BY slot DESC LIMIT 1
            """, (namespace, study)).fetchone()
            if row is None:
                return None
            next_rev = int(row[2]) + 1
            db.execute(
                "UPDATE reviews SET state = 'ACTIVE', holder = ?, incarnation = ?, claim_rev = ?, "
                "claimed_at_utc = ?, lease_expires_utc = ? WHERE id = ?",
                (holder, incarnation, next_rev, current.isoformat(), expires.isoformat(), row[0]),
            )
            return ReviewLease(row[0], json.loads(row[1]), next_rev, holder, incarnation, expires)

    def renew_lease(
        self, cycle: str, *, holder: str, claim_rev: int, incarnation: str,
        lease_ttl_s: float = 7200.0, now_utc: datetime | None = None,
    ) -> ReviewLease:
        if lease_ttl_s <= 0 or lease_ttl_s > 8 * 3600:
            raise ValueError("Review lease duration must be positive and at most eight hours")
        current = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        expires = current + timedelta(seconds=lease_ttl_s)
        with closing(connect_journal(self.path, isolation_level=None)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT snapshot, state, holder, incarnation, claim_rev, lease_expires_utc "
                "FROM reviews WHERE id = ?",
                (cycle,),
            ).fetchone()
            if row is None or row[1] != "ACTIVE" or (row[2], row[3], row[4]) != (holder, incarnation, claim_rev):
                raise ProtocolError(ErrorCode.STALE_CLAIM_REV, "Review lease is not active for this holder")
            if row[5] is not None and current >= datetime.fromisoformat(row[5]):
                raise ProtocolError(ErrorCode.STALE_CLAIM_REV, "Review lease has already expired")
            next_rev = claim_rev + 1
            db.execute(
                "UPDATE reviews SET claim_rev = ?, lease_expires_utc = ? WHERE id = ?",
                (next_rev, expires.isoformat(), cycle),
            )
            return ReviewLease(cycle, json.loads(row[0]), next_rev, holder, incarnation, expires)

    def claim(self, namespace: str, study: str) -> tuple[str, d.JSONMap] | None:
        lease = self.claim_lease(namespace, study)
        return (lease.cycle_id, lease.snapshot) if lease is not None else None

    def record_wave_ref(self, cycle: str, wave_id: str) -> None:
        with closing(connect_journal(self.path, isolation_level=None)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT wave_refs_json FROM reviews WHERE id = ?", (cycle,)).fetchone()
            if row is None:
                raise ValueError("Unknown review cycle")
            refs = list(json.loads(row[0] or "[]"))
            if wave_id not in refs:
                refs.append(wave_id)
                db.execute(
                    "UPDATE reviews SET wave_refs_json = ? WHERE id = ?",
                    (d.canonical_json(refs).decode("utf-8"), cycle),
                )

    def state_of(self, cycle: str) -> tuple[str, str | None] | None:
        with closing(connect_journal(self.path, isolation_level=None)) as db:
            row = db.execute("SELECT state, archive FROM reviews WHERE id = ?", (cycle,)).fetchone()
        return (str(row[0]), row[1]) if row is not None else None

    def reconcile_abandoned(
        self, namespace: str, study: str, *, current_incarnation: str,
        now_utc: datetime | None = None, waves: WorkerPool | None = None,
        cancel_live: bool = False, claim: d.ClaimToken | None = None,
    ) -> str | None:
        """Transition a dead or expired ACTIVE review to NEEDS_BACKFILL after reconciling its wave sessions."""
        current = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with closing(connect_journal(self.path, isolation_level=None)) as db:
            row = db.execute(
                "SELECT id, incarnation, lease_expires_utc, wave_refs_json FROM reviews "
                "WHERE namespace = ? AND study = ? AND state = 'ACTIVE'",
                (namespace, study),
            ).fetchone()
        if row is None:
            return None
        cycle, stored_incarnation, expires_text, wave_refs_raw = row
        expired = bool(expires_text and current >= datetime.fromisoformat(expires_text))
        incarnation_changed = bool(stored_incarnation != current_incarnation)
        if not (expired or incarnation_changed):
            return None
        if waves is not None:
            for wave_id in json.loads(wave_refs_raw or "[]"):
                ref = d.WaveRef(wave_id)
                try:
                    receipt = waves.reconcile(ref, cancel=cancel_live, claim=claim)
                except KeyError:
                    continue
                if receipt.state == "UNKNOWN":
                    raise ProtocolError(
                        ErrorCode.EXECUTION_UNKNOWN,
                        f"Wave {wave_id} still has unconfirmed live agent sessions",
                    )
        with closing(connect_journal(self.path, isolation_level=None)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute(
                "UPDATE reviews SET state = 'NEEDS_BACKFILL' WHERE id = ? AND state = 'ACTIVE' AND archive IS NULL",
                (cycle,),
            ).rowcount
        return str(cycle) if updated == 1 else None

    def stage_archive(self, cycle: str, archive: d.ArtifactRef) -> None:
        with closing(connect_journal(self.path)) as db, db:
            if not db.execute(
                "UPDATE reviews SET archive=? WHERE id=? AND state='ACTIVE' AND (archive IS NULL OR archive=?)",
                (archive.sha256, cycle, archive.sha256),
            ).rowcount:
                raise ValueError("Review archive differs or lease is no longer active")

    def pending_ack(self, namespace: str, study: str) -> tuple | None:
        with closing(connect_journal(self.path)) as db:
            return db.execute(
                "SELECT id, archive FROM reviews WHERE namespace=? AND study=? AND state='ACTIVE' "
                "AND archive IS NOT NULL", (namespace, study),
            ).fetchone()

    def record(self, cycle: str, archive: d.ArtifactRef | None, *, approval: d.Obligation | None = None) -> None:
        """A missing archive requires backfill. Do not start a second worker on an UNKNOWN slot."""
        status, digest = ("ARCHIVED", archive.sha256) if archive else ("NEEDS_BACKFILL", None)
        with closing(connect_journal(self.path, isolation_level=None)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state, archive FROM reviews WHERE id = ?", (cycle,)).fetchone()
            if row == (status, digest):
                return
            if row != ("ACTIVE", digest):
                raise ValueError("The cycle is not claimed or the staged archive differs")
            if archive and (
                not approval or approval.obligation_id != f"redteam:{cycle}"
                or approval.state != d.ObligationState.SATISFIED or not approval.receipt
                or not approval.receipt.accepted or approval.receipt.evidence_ref != digest
            ):
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Authority did not accept the review archive")
            db.execute("UPDATE reviews SET state = ?, archive = ? WHERE id = ?", (status, digest, cycle))


class ReviewWorker:
    """Supervised end-to-end Red-Team worker connecting ReviewQueue, authority leases, WorkerPool, and CAS."""

    def __init__(
        self, runtime: LocalRuntime, queue: ReviewQueue, *,
        roles: Mapping[str, Role] | None = None,
        timeout_s: float = 7200.0,
        budget_usd: float = 20.0,
        expected_models: Mapping[str, tuple[str, str, str]] = DEFAULT_MODELS,
        verify: Callable[[d.AgentObservation, Role], Mapping] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.runtime = runtime
        self.queue = queue
        self.roles = dict(roles) if roles is not None else default_roles()
        self.timeout_s = timeout_s
        self.budget_usd = budget_usd
        self.expected_models = dict(expected_models)
        self._verify = verify
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _mint_review_obligation(self, study_id: str, cycle: str, snapshot: d.JSONMap) -> str:
        obligation_id = f"redteam:{cycle}"
        digest = d.content_digest(snapshot)
        protocol_rev = int(snapshot["protocol_rev"])
        envelope = d.TaskEnvelope(
            obligation_id, digest, protocol_rev, "ut1-review-archive/v1",
            {"cycle_id": cycle, "study_id": study_id, "namespace_id": self.runtime.namespace_id},
        )
        obligation = d.Obligation(
            obligation_id, self.runtime.namespace_id, study_id, "redteam_review", envelope,
            acceptance=d.AcceptanceMode.SCHEMA_READBACK,
        )

        def register_ob(view: object, now: d.AuthorityTime) -> d.CommitPlan:
            current = view.get_snapshot(d.AuthorityQuery(self.runtime.namespace_id, study_id))
            if any(row.obligation_id == obligation_id for row in current.obligations):
                return d.CommitPlan()
            event = d.AuthorityEvent(
                d.content_digest(("redteam_obligation", obligation_id)),
                self.runtime.namespace_id, "redteam.obligation_queued", self.runtime.owner.principal_id,
                {"obligation_id": obligation_id, "cycle_id": cycle}, study_id=study_id,
                protocol_rev=protocol_rev, created_at_utc=now.now,
            )
            return d.CommitPlan(events=(event,), changes=d.AuthorityChanges(obligations=(obligation,)))

        self.runtime.authority.transact(d.LockScope(self.runtime.namespace_id, ("namespace",)), register_ob)
        return obligation_id

    def step(self, study_id: str, *, cancel_abandoned_sessions: bool = True) -> tuple[str, d.ArtifactRef | None] | None:
        """Reconcile any crashed active slot, then run one pending 5+1+5+1 Red-Team cycle to completion."""
        incarnation = self.runtime.authority.health().store_incarnation_id
        pending = self.queue.pending_ack(self.runtime.namespace_id, study_id)
        if pending:
            cycle, digest = pending
            snapshot = self.runtime.service.status(c.StatusCommand(study_id, "full"), self.runtime.owner)
            ob = next(row for row in snapshot.obligations if row.obligation_id == f"redteam:{cycle}")
            if ob.state != d.ObligationState.SATISFIED and (
                ob.claim is None or ob.claim.store_incarnation_id != incarnation
                or ob.claim.expires_at_utc <= self.runtime.authority.authority_time().now
                or ob.state == d.ObligationState.RETRY_WAIT
            ):
                claim = self.runtime.service.next(c.NextCommand(
                    study_id, ("redteam_review",), True, target_obligation_id=ob.obligation_id,
                ), self.runtime.owner)
                if not isinstance(claim, d.CommandReceipt) or claim.error or not claim.response:
                    raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Cannot renew pending archive approval")
                ob = claim.response["obligation"]
            return self._finish_archive(cycle, d.ArtifactRef(digest), ob)
        now = self._clock()
        self.queue.reconcile_abandoned(
            self.runtime.namespace_id, study_id, current_incarnation=incarnation,
            now_utc=now, waves=self.runtime.waves, cancel_live=cancel_abandoned_sessions,
        )
        wave_ttl_s = min(8 * 3600.0, max(300.0, self.timeout_s / 2))
        lease = self.queue.claim_lease(
            self.runtime.namespace_id, study_id, holder=self.runtime.owner.principal_id,
            incarnation=incarnation, lease_ttl_s=wave_ttl_s, now_utc=now,
        )
        if lease is None:
            return None
        cycle, frozen = lease.cycle_id, lease.snapshot
        obligation_id = self._mint_review_obligation(study_id, cycle, frozen)
        claimed = self.runtime.service.next(
            c.NextCommand(study_id=study_id, kinds=("redteam_review",), claim=True, lease_ttl_s=wave_ttl_s,
                          target_obligation_id=obligation_id),
            self.runtime.owner,
        )
        if not isinstance(claimed, d.CommandReceipt) or claimed.error is not None or not claimed.response:
            self.queue.record(cycle, None)
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Could not acquire authority lease for Red-Team cycle")
        ob: d.Obligation = claimed.response["obligation"]
        token: d.ClaimToken = claimed.response["claim"]
        current_review_lease = lease
        wave_counter = 0

        def claim_for_wave(requested_s: float) -> d.ClaimToken:
            nonlocal token, ob, current_review_lease, wave_counter
            wave_counter += 1
            ttl = min(8 * 3600.0, max(300.0, requested_s + 60.0))
            if wave_counter == 1:
                return token
            current_review_lease = self.queue.renew_lease(
                cycle, holder=self.runtime.owner.principal_id, claim_rev=current_review_lease.claim_rev,
                incarnation=self.runtime.authority.health().store_incarnation_id,
                lease_ttl_s=ttl, now_utc=self._clock(),
            )
            renewed = self.runtime.service.next(
                c.NextCommand(
                    study_id=study_id, claim=True, lease_ttl_s=ttl,
                    renew_obligation_id=obligation_id, claim_rev=token.claim_rev,
                ),
                self.runtime.owner,
            )
            if not isinstance(renewed, d.CommandReceipt) or renewed.error is not None:
                code = renewed.error.code if isinstance(renewed, d.CommandReceipt) and renewed.error else (
                    ErrorCode.STALE_CLAIM_REV
                )
                raise ProtocolError(code, "Authority rejected review lease renewal")
            ob = renewed.response["obligation"]
            token = renewed.response["claim"]
            return token

        allowed_refs = frozenset(str(item) for item in frozen.get("evidence_refs", ()))
        verifier = self._verify or role_output_verifier(
            self.runtime.artifacts, self.runtime.owner,
            allowed_evidence_refs=allowed_refs if allowed_refs else None,
        )

        def read_cas(ref: d.ArtifactRef) -> bytes:
            with self.runtime.artifacts.open(ref, None, self.runtime.owner) as stream:
                return stream.read()

        def write_cas(raw: bytes) -> d.ArtifactRef:
            return self.runtime.artifacts.put(
                d.BlobPut(media_type="application/json"), (raw,), self.runtime.owner,
            ).ref

        def is_durable(ref: d.ArtifactRef) -> bool:
            return self.runtime.artifacts.verify(ref, self.runtime.owner).verified

        redteam = RedTeam(
            self.runtime.waves, self.roles,
            wait=self.runtime.waves.wait,
            verify=verifier, expected_models=self.expected_models,
            archive=lambda members: archive_wave(
                members, cycle_id=cycle, input_digest=ob.envelope.input_digest,
                read=read_cas, write=write_cas, durable=is_durable,
            ),
            on_wave_dispatched=lambda wave_id: self.queue.record_wave_ref(cycle, wave_id),
        )
        try:
            archive_ref = redteam.run(
                cycle, frozen, claim_for_wave, timeout_s=self.timeout_s, budget_usd=self.budget_usd,
            )
        except Exception:
            self.queue.record(cycle, None)
            self.runtime.service.ack(
                c.AckCommand(obligation_id, token.claim_rev, "failed", ob.envelope),
                self.runtime.owner,
            )
            raise
        self.queue.stage_archive(cycle, archive_ref)
        return self._finish_archive(cycle, archive_ref, ob)

    def _finish_archive(
        self, cycle: str, archive_ref: d.ArtifactRef, ob: d.Obligation,
    ) -> tuple[str, d.ArtifactRef]:
        if not self.runtime.artifacts.verify(archive_ref, self.runtime.owner).verified:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Review archive unavailable")
        if ob.state != d.ObligationState.SATISFIED:
            ack = self.runtime.service.ack(c.AckCommand(
                ob.obligation_id, ob.claim_rev, "ok", ob.envelope,
                {"input_digest": ob.envelope.input_digest, "artifact_ref": archive_ref.sha256},
                idempotency_key=f"archive:{cycle}:{ob.claim_rev}:{archive_ref.sha256}",
            ), self.runtime.owner)
            if ack.error:
                raise ProtocolError(ack.error.code, ack.error.message)
            ob = ack.response["obligation"]
        self.queue.record(cycle, archive_ref, approval=ob)
        return cycle, archive_ref
