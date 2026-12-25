"""Configurable multi-agent review and arbitration waves with primary-source verification."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from time import monotonic
from urllib.parse import urlsplit

from looplab.adapters.sqlite import connect as connect_journal, retry_sqlite_busy
from looplab.core.ports import ArtifactStore, WaveExecutor
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.acceptance import validate_json_schema

SCHEMA_VERSION = "looplab-review/v1"

_SECRET_LEAK = re.compile(
    r"(?:OPENAI_API_KEY|ANTHROPIC_API_KEY|KIMI_API_KEY|GEMINI_API_KEY|LOOPLAB_OWNER_TOKEN|LOOPLAB_WORKER_TOKEN)"
    r"\s*[:=]\s*\S+|Authorization\s*:\s*Bearer\s+\S+",
    re.IGNORECASE,
)

FINDING_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["claim", "evidence_refs", "scope", "falsifier", "uncertainty"],
    "properties": {
        "claim": {"type": "string", "minLength": 1},
        "evidence_refs": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
        "scope": {"type": "string", "minLength": 1},
        "falsifier": {"type": "string", "minLength": 1},
        "uncertainty": {"type": "string", "minLength": 1},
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


def build_role_output_schema(
    roles: Sequence[str], *, rounds: int = 2, schema_version: str = SCHEMA_VERSION,
) -> dict[str, object]:
    """Construct a strict JSON schema for reviewer and arbiter outputs."""
    if not roles or rounds < 1:
        raise ValueError("Review schema requires at least one role and one round")
    return {
        "type": "object",
        "required": [
            "schema_version", "role", "cycle_id", "round", "input_digest", "session", "findings", "verification_gaps",
        ],
        "properties": {
            "schema_version": {"const": schema_version},
            "role": {"enum": list(dict.fromkeys(roles))},
            "cycle_id": {"type": "string", "minLength": 1},
            "round": {"enum": list(range(1, rounds + 1))},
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


def cycle_id(namespace: str, study: str, scheduled_utc: datetime, *, cadence_hours: int = 8) -> str:
    """Derive a deterministic review cycle digest aligned to a UTC hour cadence."""
    if scheduled_utc.tzinfo is None or cadence_hours < 1 or 24 % cadence_hours != 0:
        raise ValueError("A review cycle requires a UTC timestamp and a divisor of 24 hours")
    slot = scheduled_utc.astimezone(timezone.utc)
    if slot.hour % cadence_hours or slot.minute or slot.second or slot.microsecond:
        raise ValueError(f"Review cycle must start on a {cadence_hours}-hour UTC boundary")
    return d.content_digest((namespace, study, slot))


@dataclass(frozen=True, slots=True)
class RoleProfile:
    provider: str
    model: str
    reasoning: str = "high"
    launcher_digest: str = "verified-launcher"
    prompt_text: str = ""


@dataclass(frozen=True, slots=True)
class RoleArtifact:
    role: str
    ref: d.ArtifactRef
    session: str
    input_digest: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class PanelConfig:
    reviewers: Mapping[str, RoleProfile]
    arbiter_role: str
    arbiter: RoleProfile
    rounds: int = 2
    require_diverse_providers: bool = True
    require_diverse_models: bool = False
    schema_version: str = SCHEMA_VERSION
    prompts: Mapping[str, str] = field(default_factory=dict)

    def all_roles(self) -> dict[str, RoleProfile]:
        return {**self.reviewers, self.arbiter_role: self.arbiter}


def role_output_verifier(
    artifacts: ArtifactStore, access: d.AccessContext, *,
    roles: Sequence[str], rounds: int = 2, schema_version: str = SCHEMA_VERSION,
    allowed_evidence_refs: frozenset[str] | None = None,
) -> Callable[[d.AgentObservation, RoleProfile], dict[str, object]]:
    """Validate structured JSON review output, check secret-free text and evidence scope, and store in CAS."""
    schema = build_role_output_schema(roles, rounds=rounds, schema_version=schema_version)

    def verify(observation: d.AgentObservation, role: RoleProfile) -> dict[str, object]:
        raw_text = observation.output.get("text")
        if isinstance(raw_text, str):
            if _SECRET_LEAK.search(raw_text):
                raise ValueError("Role output contains forbidden credential material")
            parsed = json.loads(raw_text)
        elif isinstance(observation.output, Mapping) and "schema_version" in observation.output:
            if _SECRET_LEAK.search(d.canonical_json(observation.output).decode()):
                raise ValueError("Role output contains forbidden credential material")
            parsed = dict(observation.output)
        else:
            raise ValueError("Role output must provide machine-readable JSON")
        validate_json_schema(parsed, schema)
        if not isinstance(parsed, Mapping):
            raise ValueError("Role output must be a JSON object")
        if allowed_evidence_refs is not None:
            for finding in parsed["findings"]:
                refs = set(finding["evidence_refs"])
                if not refs <= allowed_evidence_refs:
                    raise ValueError("Role output cited undisclosed or unverified evidence references")
        encoded = d.canonical_json(parsed)
        stored = artifacts.put(
            d.BlobPut(
                media_type="application/json",
                size_bytes=len(encoded),
                expected_sha256=sha256(encoded).hexdigest(),
            ),
            (encoded,),
            access,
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


class ReviewPanel:
    """Execute N rounds of parallel multi-agent review followed by independent arbitration."""

    def __init__(
        self,
        waves: WaveExecutor,
        config: PanelConfig,
        *,
        wait: Callable[[d.WaveRef, float], d.WaveReceipt],
        verify: Callable[[d.AgentObservation, RoleProfile], Mapping[str, object]],
        archive: Callable[[tuple[RoleArtifact, ...]], d.ArtifactRef],
        on_wave_dispatched: Callable[[str], None] | None = None,
    ) -> None:
        if not config.reviewers or config.arbiter_role in config.reviewers or config.rounds < 1:
            raise ValueError("PanelConfig requires distinct reviewer roles, an arbiter role, and rounds >= 1")
        all_profiles = config.all_roles()
        if any(not p.provider or not p.model or not p.launcher_digest for p in all_profiles.values()):
            raise ValueError("Every role profile requires provider, model, and launcher_digest")
        if config.require_diverse_providers and len(config.reviewers) >= 2:
            if len({p.provider for p in config.reviewers.values()}) < 2:
                raise ValueError("Diverse panel requires at least two distinct model providers")
            if config.arbiter.model in {p.model for p in config.reviewers.values()}:
                raise ValueError("Arbiter must use a model distinct from the review panel")
        elif config.require_diverse_models and len(config.reviewers) >= 2:
            if len({p.model for p in config.reviewers.values()}) < 2:
                raise ValueError("Diverse panel requires at least two distinct reviewer models")
            if config.arbiter.model in {p.model for p in config.reviewers.values()}:
                raise ValueError("Arbiter must use a model distinct from the review panel")
        self.waves = waves
        self.config = config
        self.roles = all_profiles
        self.reviewer_names = tuple(config.reviewers)
        self.wait = wait
        self.verify = verify
        self.archive = archive
        self._on_wave_dispatched = on_wave_dispatched

    def _prompt_for(self, role_name: str) -> str:
        if role_name in self.config.prompts:
            return self.config.prompts[role_name]
        if self.roles[role_name].prompt_text:
            return self.roles[role_name].prompt_text
        return f"Role: {role_name}. Return strict {self.config.schema_version} JSON grounded in frozen evidence."

    def _wave(
        self, cycle: str, round_no: int, names: tuple[str, ...], inputs: d.JSONMap,
        claim: d.ClaimToken, *, deadline: float, timeout_s: float, budget_usd: float,
    ) -> tuple[RoleArtifact, ...]:
        identity = d.content_digest((cycle, round_no, names))
        digest = d.content_digest(inputs)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Review cycle deadline elapsed")
        context = {"cycle_id": cycle, "round": round_no, "input_digest": digest, "accelerator_count": 0}
        invocations = tuple(
            d.AgentInvocation(
                d.TaskEnvelope(
                    claim.obligation_id,
                    digest,
                    int(inputs["protocol_rev"]),
                    self.config.schema_version,
                    {
                        **inputs,
                        **context,
                        "role": name,
                        "reasoning": self.roles[name].reasoning,
                        "launcher_digest": self.roles[name].launcher_digest,
                        "prompt": (
                            self._prompt_for(name)
                            + "\nFrozen inputs:\n"
                            + d.canonical_json({**inputs, **context, "role": name}).decode()
                        ),
                    },
                ),
                self.roles[name].provider,
                self.roles[name].model,
                claim,
                timeout_s,
                budget_usd / len(names),
            )
            for name in names
        )
        if self._on_wave_dispatched is not None:
            self._on_wave_dispatched(identity)
        reference = self.waves.dispatch(d.WaveOrder(identity, invocations, len(names)), d.ActionKey(identity))
        outcome = self.wait(reference, remaining)
        if (
            outcome.wave != reference or outcome.state != "SUCCEEDED" or not outcome.manifest_ref
            or len(outcome.observations) != len(names)
        ):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The review wave requires backfill")
        results: dict[str, RoleArtifact] = {}
        for name, observation in zip(names, outcome.observations, strict=True):
            if not observation.evidence_ref:
                raise ValueError("Wave roles or evidence are incomplete")
            role = self.roles[name]
            row = self.verify(observation, role)
            if (
                observation.state != "SUCCEEDED"
                or row.get("input_digest") != digest
                or row.get("role") != name
                or row.get("cycle_id") not in (None, cycle)
                or row.get("round") not in (None, round_no)
                or row.get("provider") != role.provider
                or row.get("model") != role.model
                or row.get("launcher_digest") != role.launcher_digest
                or row.get("reasoning") != role.reasoning
                or row.get("accelerator_count") != 0
                or row.get("devices_isolated") is not True
                or not row.get("session")
                or not isinstance(row.get("ref"), d.ArtifactRef)
                or type(row.get("size_bytes")) is not int
                or int(row["size_bytes"]) <= 0
            ):
                raise ValueError(f"Unverified launch or artifact for {name}")
            results[name] = RoleArtifact(
                name, row["ref"], str(row["session"]), digest, int(row["size_bytes"]),
            )
        if len({item.session for item in results.values()}) != len(names):
            raise ValueError("Review slots require independent sessions")
        return tuple(results[name] for name in names)

    def run(
        self, cycle: str, frozen: d.JSONMap, claim: ClaimSource, *, timeout_s: float, budget_usd: float,
    ) -> d.ArtifactRef:
        if not cycle or not 0 < timeout_s <= 24 * 3600 or not 0 <= budget_usd < float("inf"):
            raise ValueError("Provide a finite review cycle timeout and nonnegative USD budget")
        if not all(frozen.get(key) for key in ("protocol_rev", "input_hashes", "registry_heads", "evidence_refs")):
            raise ValueError("Review requires frozen evidence_refs, input_hashes, protocol_rev, and registry_heads")
        total_waves = 2 * self.config.rounds
        deadline = monotonic() + timeout_s
        wave_timeout = timeout_s / total_waves
        bounds = {"deadline": deadline, "timeout_s": wave_timeout, "budget_usd": budget_usd / total_waves}
        inputs: dict[str, object] = {**frozen, "previous_arbitration": None}
        artifacts: tuple[RoleArtifact, ...] = ()
        for round_no in range(1, self.config.rounds + 1):
            panel_claim = claim(wave_timeout) if callable(claim) else claim
            review = self._wave(cycle, round_no, self.reviewer_names, inputs, panel_claim, **bounds)
            arbiter_claim = claim(wave_timeout) if callable(claim) else claim
            arbitration = self._wave(
                cycle, round_no, (self.config.arbiter_role,),
                {**inputs, "accepted_reviews": review}, arbiter_claim, **bounds,
            )
            artifacts += review + arbitration
            if len({item.session for item in artifacts}) != len(artifacts):
                raise ValueError("A new review slot reused an earlier session")
            inputs = {**frozen, "previous_arbitration": arbitration[0].ref}
        return self.archive(artifacts)


class ReviewQueue:
    """Durable SQLite queue for scheduled review cycles with crash-safe status transitions."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)

        def init_db() -> None:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("BEGIN IMMEDIATE")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS review_cycles (
                        cycle_id TEXT PRIMARY KEY,
                        study_id TEXT NOT NULL,
                        state TEXT NOT NULL,
                        snapshot_json BLOB NOT NULL,
                        archive_sha256 TEXT
                    )
                """)
                db.execute("COMMIT")

        retry_sqlite_busy(init_db)

    def offer(self, cycle: str, study_id: str, snapshot: Mapping[str, object]) -> bool:
        body = d.canonical_json(snapshot)

        def insert_cycle() -> bool:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                inserted = db.execute(
                    "INSERT OR IGNORE INTO review_cycles (cycle_id, study_id, state, snapshot_json) "
                    "VALUES (?, ?, 'PENDING', ?)",
                    (cycle, study_id, body),
                ).rowcount == 1
                db.execute("COMMIT")
                return inserted

        return retry_sqlite_busy(insert_cycle)

    def complete(self, cycle: str, archive_ref: d.ArtifactRef) -> None:
        def mark_done() -> None:
            with closing(connect_journal(self.path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE review_cycles SET state='COMPLETED', archive_sha256=? WHERE cycle_id=?",
                    (archive_ref.sha256, cycle),
                )
                db.execute("COMMIT")

        retry_sqlite_busy(mark_done)

    def status(self, cycle: str) -> dict[str, object] | None:
        def read_row() -> tuple[object, ...] | None:
            with closing(connect_journal(self.path)) as db:
                return db.execute(
                    "SELECT study_id, state, snapshot_json, archive_sha256 FROM review_cycles WHERE cycle_id=?",
                    (cycle,),
                ).fetchone()

        row = retry_sqlite_busy(read_row)
        if row is None:
            return None
        return {
            "cycle_id": cycle,
            "study_id": row[0],
            "state": row[1],
            "snapshot": json.loads(row[2]),
            "archive_sha256": row[3],
        }


def _source_metadata(row: Mapping[str, object]) -> bool:
    try:
        url = urlsplit(str(row.get("url", "")))
    except (ValueError, TypeError, AttributeError):
        return False
    digest = row.get("material_sha256")
    return (
        row.get("status") == "VERIFIED_PRIMARY"
        and url.scheme == "https" and bool(url.hostname)
        and not url.username and not url.password
        and isinstance(digest, str) and len(digest) == 64
        and not (set(digest) - set("0123456789abcdef"))
        and all(
            row.get(field)
            for field in (
                "primary_id", "version", "retrieved_utc", "locator",
                "claim", "comparator", "transfer_limits", "query",
            )
        )
    )


def verify_source(row: Mapping[str, object], material: bytes) -> bool:
    """Confirm primary-source HTTPS metadata and exact SHA-256 content match."""
    return _source_metadata(row) and bool(material) and sha256(material).hexdigest() == row["material_sha256"]


def overlaps(
    candidate: Mapping[str, object],
    active: Sequence[Mapping[str, object]],
    *,
    decide: Callable[[Mapping[str, object], Mapping[str, object]], str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Detect exact fingerprint or mechanism overlaps against active/killed items."""
    confirmed: list[str] = []
    unresolved: list[str] = []
    for entry in active:
        if entry["scope"] not in {"global", candidate["scope"]}:
            continue
        same = bool(entry.get("fingerprint")) and entry["fingerprint"] == candidate["fingerprint"]
        verdict = "overlap" if same else decide(candidate, entry)
        if verdict == "overlap":
            confirmed.append(str(entry["id"]))
        elif verdict != "distinct":
            unresolved.append(str(entry["id"]))
    return tuple(confirmed), tuple(unresolved)


def deep_research(
    candidates: Sequence[Mapping[str, object]],
    *,
    active: Sequence[Mapping[str, object]],
    fetch: Callable[[Mapping[str, object]], bytes],
    decide: Callable[[Mapping[str, object], Mapping[str, object]], str],
) -> tuple[Mapping[str, object], ...]:
    """Filter candidate hypotheses requiring verified primary sources and zero active overlaps."""
    return tuple(
        candidate for candidate in candidates
        if isinstance(sources := candidate.get("sources"), Sequence) and sources
        and all(_source_metadata(row) and verify_source(row, fetch(row)) for row in sources)
        and overlaps(candidate, active, decide=decide) == ((), ())
    )
