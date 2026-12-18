"""SQLite implementation of Port 8 and declarative blade discovery."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
from importlib import metadata
import json
from math import isfinite
from pathlib import Path
import re
import sqlite3

from threading import BoundedSemaphore, RLock, Thread
from typing import Any

import yaml

from looplab.adapters.sqlite import connect as connect_journal, retry_sqlite_busy
from looplab.core.policy import compile_blocking_if
from looplab.protocol.dto import (
    AcceptanceReceipt, BladeRevision, BladeSelection, FixtureRef, FrozenManifest, JSONMap,
    OwnerGrant, PolicySnapshot, TaskEnvelope, TestReport, Trigger, VerifiedBundle, canonical_json,
    content_digest,
)
from looplab.protocol.errors import ErrorCode, ProtocolError

MANUAL = "blade.manual"
CRON = "blade.cron"
EVERY_SECONDS = "blade.every_s"
EVERY_NODES = "blade.every_nodes"
ACCELERATOR_GATE = "accelerator_lease_grant"
_SCHEDULES = {MANUAL: "manual", CRON: "cron", EVERY_SECONDS: "every_s", EVERY_NODES: "every_nodes"}
_MODES = frozenset({"off", "async", "advisory", "blocking"})
_ACTIONS = frozenset({"hold_transition", "degrade_advisory", "skip_recorded"})
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_SHA = re.compile(r"(?:sha256:)?[0-9a-f]{64}\Z")
_CRON_BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_MONTH_NAMES = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_WEEKDAY_NAMES = ("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT")
_CRON_ALIASES: tuple[Mapping[str, int], ...] = (
    {}, {}, {},
    dict(zip(_MONTH_NAMES, range(1, 13), strict=True)),
    dict(zip(_WEEKDAY_NAMES, range(7), strict=True)),
)
_CRON_ITEM = re.compile(r"(\*|[0-9]+)(?:-([0-9]+))?(?:/([0-9]+))?")
_MAX_MANIFEST_BYTES = 256 * 1024
_TIMEOUT_REASON = "Blade execution timed out"
_WORKER_CAPACITY_REASON = "Blade worker capacity reached"
Runner = Callable[[TaskEnvelope], AcceptanceReceipt]
FixtureLoader = Callable[[FixtureRef], Mapping[str, JSONMap]]


def invalid(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.INVALID_REQUEST, message)


def require_owner(actor: OwnerGrant) -> None:
    if not actor.access.principal_id or not actor.access.namespace_id:
        raise ProtocolError(ErrorCode.UNAUTHENTICATED, "An authenticated owner is required")
    if actor.access.role != "owner":
        raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "An authenticated owner is required")


def _mapping(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or any(type(key) is not str for key in value):
        raise invalid(f"{field} must be a mapping with string keys")
    return dict(value)


def _identifier(value: object, field: str) -> str:
    if type(value) is not str or not _IDENTIFIER.fullmatch(value):
        raise invalid(f"{field} must be an identifier")
    return value


def _text(value: object, field: str) -> str:
    if type(value) is not str or not value.strip():
        raise invalid(f"{field} must be a nonempty string")
    return value


def _number(value: object, field: str, minimum: float, maximum: float = 1e12) -> float:
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise invalid(f"{field} must be a number between {minimum} and {maximum}")
    return float(value)


def _integer(value: object, field: str, minimum: int, maximum: int = 2**31 - 1) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise invalid(f"{field} must be an integer between {minimum} and {maximum}")
    return value


def _items(value: object, field: str) -> tuple[object, ...]:
    if not isinstance(value, (list, tuple)):
        raise invalid(f"{field} must be a list")
    return tuple(value)


def _names(value: object, field: str, *, wildcard: bool = False) -> tuple[str, ...]:
    names = tuple(
        item if wildcard and item == "*" else _identifier(item, field) for item in _items(value, field)
    )
    if len(set(names)) != len(names):
        raise invalid(f"{field} contains a duplicate")
    return names


def _digest(value: object, field: str) -> str:
    if type(value) is not str or not _SHA.fullmatch(value):
        raise invalid(f"{field} must be a SHA-256 digest")
    return value.removeprefix("sha256:")


def _json(value: object) -> bytes:
    # JSON would silently convert integer keys and admit cycles until recursion fails.
    def validate(item: object, depth: int) -> None:
        if depth > 64:
            raise TypeError
        if isinstance(item, Mapping):
            for child in _mapping(item, "JSON object").values():
                validate(child, depth + 1)
        elif isinstance(item, (list, tuple)):
            for child in item:
                validate(child, depth + 1)
        elif item is not None and type(item) not in (str, bool, int, float):
            raise TypeError

    try:
        validate(value, 0)
        return canonical_json(value)
    except (TypeError, ValueError, RecursionError):
        raise invalid("Blade data must contain finite JSON values") from None


def compile_enforcement(value: str) -> Callable[[JSONMap], bool]:
    """Bind the outer quoted-literal syntax and compile the kernel's closed AST."""
    if type(value) is str and value in _MODES:
        return lambda context: value == "blocking"
    prefix = "blocking_if("
    if type(value) is str and value.startswith(prefix) and value.endswith(")") and len(value) <= 4096:
        try:
            quoted = ast.parse(value[len(prefix):-1].strip(), mode="eval").body
        except (SyntaxError, ValueError, RecursionError):
            quoted = None
        if isinstance(quoted, ast.Constant) and type(quoted.value) is str:
            return compile_blocking_if(quoted.value)
    raise invalid("Invalid blade enforcement")


def can_block(value: str) -> bool:
    return value == "blocking" or value.startswith("blocking_if(")


def _cron_field(field: str, bounds: tuple[int, int], aliases: Mapping[str, int]) -> frozenset[int]:
    """Resolve aliases and expand a single cron field into its eligible values."""
    low, high = bounds
    field = re.sub(r"[A-Z]+", lambda match: str(aliases.get(match[0], match[0])), field.upper())
    values: set[int] = set()
    for item in field.split(","):
        match = _CRON_ITEM.fullmatch(item)
        if match is None:
            raise invalid("Invalid cron field")
        first, last, step = match.groups()
        stride = int(step) if step else 1
        if first == "*":
            if last is not None:
                raise invalid("Invalid cron range")
            start, end = low, high
        else:
            start = int(first)
            end = int(last) if last else (high if step else start)
        if not low <= start <= end <= high or not 1 <= stride <= high - low + 1:
            raise invalid("Cron field is out of range")
        values.update(range(start, end + 1, stride))
    if bounds == (0, 7) and 7 in values:
        values.remove(7)
        values.add(0)
    return frozenset(values)


@dataclass(frozen=True, slots=True)
class Cron:
    """Five UTC cron fields with ranges, steps, and month/weekday aliases."""

    fields: tuple[frozenset[int], ...]
    day_wildcard: bool
    weekday_wildcard: bool

    @classmethod
    def parse(cls, expression: str) -> Cron:
        expression = _text(expression, "on.cron")
        if len(expression) > 256:
            raise invalid("Cron requires five fields")
        parts = expression.split()
        if len(parts) != 5:
            raise invalid("Cron requires five fields")
        fields = tuple(
            _cron_field(field, bounds, aliases)
            for field, bounds, aliases in zip(parts, _CRON_BOUNDS, _CRON_ALIASES, strict=True)
        )
        return cls(fields, parts[2].startswith("*"), parts[4].startswith("*"))

    def matches(self, now: datetime) -> bool:
        """Match the UTC instant, interpreting a naive value as UTC."""
        if now.utcoffset() is not None:
            now = now.astimezone(timezone.utc)
        minutes, hours, days, months, weekdays = self.fields
        day = now.day in days
        weekday = (now.weekday() + 1) % 7 in weekdays
        date_matches = day and weekday if self.day_wildcard or self.weekday_wildcard else day or weekday
        return now.minute in minutes and now.hour in hours and now.month in months and date_matches


def expected_pass(value: object) -> bool:
    if value is True or value == "pass":
        return True
    if value is False or value == "fail":
        return False
    raise invalid("A fixture verdict must be pass or fail")


def _normalize_implementation(value: object, code_digest: str | None) -> dict[str, Any]:
    """Bind the implementation descriptor to the verified code digest."""
    implementation = _mapping(value, "implementation")
    if "adapter" in implementation:
        _identifier(implementation["adapter"], "implementation.adapter")
    if "entry" in implementation:
        _text(implementation["entry"], "implementation.entry")
    digest = _digest(code_digest if code_digest is not None else implementation.get("digest"), "Code digest")
    if "digest" in implementation and _digest(implementation["digest"], "implementation.digest") != digest:
        raise invalid("Implementation and bundle code digests differ")
    implementation["digest"] = digest
    return implementation


def _normalize_triggers(value: object) -> dict[str, Any]:
    """Validate event names, timer expressions, and the manual trigger."""
    on = _mapping(value, "on")
    if on.keys() - {"events", "cron", "every_s", "every_nodes", "manual"}:
        raise invalid("Unknown blade trigger")
    on["events"] = _names(on.get("events", ()), "on.events")
    if set(on["events"]) & _SCHEDULES.keys():
        raise invalid("Schedule triggers must use their dedicated manifest fields")
    if on.get("cron") is not None:
        Cron.parse(on["cron"])
    for key, low in (("every_s", 15), ("every_nodes", 1)):
        if on.get(key) is not None:
            _integer(on[key], f"on.{key}", low)
    on["manual"] = on.get("manual", False)
    if type(on["manual"]) is not bool or not any(on.values()):
        raise invalid("A blade requires at least one valid trigger")
    return on


def _normalize_selftest(value: object) -> dict[str, Any]:
    """Require both fixture groups and verify each case's expected verdict."""
    selftest = _mapping(value, "selftest")
    if set(selftest) != {"positive", "negative"}:
        raise invalid("Selftest requires positive and negative cases")
    for group, expectation in (("positive", False), ("negative", True)):
        cases = tuple(_mapping(item, f"selftest.{group}") for item in _items(selftest[group], f"selftest.{group}"))
        if not cases:
            raise invalid("Selftest requires positive and negative cases")
        for case in cases:
            if ("fixture" in case) == ("input" in case) or expected_pass(case.get("expected")) != expectation:
                raise invalid(f"Selftest {group} requires a fixture or input and the corresponding verdict")
            if "fixture" in case:
                _text(case["fixture"], "fixture")
            else:
                _mapping(case["input"], "fixture input")
        selftest[group] = cases
    return selftest


def _normalize_limits(body: dict[str, Any]) -> None:
    """Resolve execution limits and fallback into their canonical fields."""
    timeout = _mapping(body.get("timeout", {}), "timeout")
    execution = _number(body.get("timeout_s", timeout.get("execution_s", 20)), "timeout_s", 0.001, 3600)
    total = _number(timeout.get("total_s", execution), "timeout.total_s", execution, 3600)
    body["timeout_s"] = execution
    body["timeout"] = {**timeout, "execution_s": execution, "total_s": total}
    budget = _mapping(body.get("budget", {}), "budget")
    body["budget_usd"] = _number(body.get("budget_usd", budget.get("llm_usd", 0)), "budget_usd", 0)
    body["budget"] = {**budget, "llm_usd": body["budget_usd"]}
    fallback = body.get("fallback", {"action": "hold_transition"})
    fallback = {"action": fallback} if type(fallback) is str else _mapping(fallback, "fallback")
    if type(fallback.get("action")) is not str or fallback["action"] not in _ACTIONS:
        raise invalid("Unknown blade fallback")
    if "reason" in fallback:
        _text(fallback["reason"], "fallback.reason")
    body["fallback"] = fallback


def _normalize_dependencies(value: object) -> tuple[dict[str, str], ...]:
    """Require unique blade dependencies with current evidence."""
    dependencies = []
    for item in _items(value, "depends_on"):
        dependency = {"blade": item} if type(item) is str else _mapping(item, "depends_on")
        if dependency.get("require", "current") != "current":
            raise invalid("Blade dependencies must require current evidence")
        dependencies.append({"blade": _identifier(dependency.get("blade"), "depends_on.blade"), "require": "current"})
    _names([item["blade"] for item in dependencies], "depends_on")
    return tuple(dependencies)


def _normalize_delivery(value: object, coalesce_by: object) -> dict[str, Any]:
    """Resolve concurrency, retry, coalescing, and rate-limit settings."""
    delivery = _mapping(value, "delivery")
    rate = _mapping(delivery.get("rate_limit", {}), "delivery.rate_limit")
    return {
        **delivery,
        "concurrency": _integer(delivery.get("concurrency", 4), "delivery.concurrency", 1, 64),
        "max_attempts": _integer(delivery.get("max_attempts", 3), "delivery.max_attempts", 1, 100),
        "coalesce_by": _names(delivery.get("coalesce_by", coalesce_by), "coalesce_by"),
        "rate_limit": {
            "burst": _integer(rate.get("burst", 60), "rate_limit.burst", 1, 100000),
            "per_s": _number(rate.get("per_s", 1), "rate_limit.per_s", 0.001),
        },
    }


def _normalize(raw: object, code_digest: str | None) -> FrozenManifest:
    """Validate and canonicalize a v1 blade manifest before pinning its digest."""
    body = _mapping(raw, "Blade manifest")
    if body.get("api_version", "looplab.blade/v1") != "looplab.blade/v1":
        raise invalid("Unsupported blade manifest version")
    body["api_version"] = "looplab.blade/v1"
    blade_id, version = (_identifier(body.get(key), key) for key in ("id", "version"))
    kind = body["kind"] = _identifier(body.get("kind", "validator"), "kind")
    tier = body.setdefault("authority_tier", "non_authority")
    if tier not in ("authority", "non_authority"):
        raise invalid("Invalid blade authority tier")
    implementation = _normalize_implementation(body.get("implementation", {}), code_digest)
    body["implementation"] = implementation
    body["on"] = _normalize_triggers(body.get("on"))
    blocks = body["blocks"] = _names(body.get("blocks", ()), "blocks")
    enforcement = body.setdefault("enforcement", "off")
    compile_enforcement(enforcement)
    if can_block(enforcement) and not blocks:
        raise invalid("Blocking enforcement requires a transition in blocks")
    origin = _mapping(body.get("origin"), "origin")
    _identifier(origin.get("type"), "origin.type")
    _text(origin.get("ref"), "origin.ref")
    body["origin"] = origin
    lifecycle = body.setdefault("lifecycle", "proposed" if origin["type"] == "rsi_proposal" else "advisory")
    if lifecycle not in ("proposed", "shadow", "advisory", "blocking"):
        raise invalid("Invalid initial blade lifecycle")
    if origin["type"] == "rsi_proposal" and lifecycle != "proposed":
        raise invalid("An RSI blade must enter as a proposal")
    body["selftest"] = _normalize_selftest(body.get("selftest"))
    _normalize_limits(body)
    body["depends_on"] = _normalize_dependencies(body.get("depends_on", ()))
    body["emits"] = _names(body.get("emits", ()), "emits")
    if set(body["emits"]) & _SCHEDULES.keys():
        raise invalid("Blades cannot emit scheduler events")
    scope = _mapping(body.get("scope", {}), "scope")
    body["scope"] = {**scope, **{
        key: _names(scope.get(key, ("*",)), f"scope.{key}", wildcard=True) for key in ("domains", "subjects")
    }}
    body["delivery"] = _normalize_delivery(body.get("delivery", {}), body.get("coalesce_by", ()))
    outputs = _mapping(body.get("outputs", {}), "outputs")
    if "schema" in outputs or "output_schema_ref" in body:
        body["output_schema_ref"] = _text(body.get("output_schema_ref", outputs.get("schema")), "Output schema")
    return FrozenManifest(
        blade_id, version, kind, content_digest(json.loads(_json(body))), implementation["digest"],
        enforcement, blocks, body,
    )


def parse_manifest(source: str | bytes, *, code_digest: str | None = None) -> FrozenManifest:
    """Load a bounded, alias-free YAML descriptor without executing plugin code."""
    try:
        if len(source if isinstance(source, bytes) else source.encode()) > _MAX_MANIFEST_BYTES:
            raise invalid("Blade manifest exceeds its size limit")
        if any(isinstance(token, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken)) for token in yaml.scan(source)):
            raise invalid("Blade manifests cannot use YAML anchors or aliases")
        root = yaml.compose(source, Loader=yaml.SafeLoader)
        for node in _yaml_mappings(root):
            keys = [key.value for key, _ in node.value if isinstance(key, yaml.ScalarNode)]
            if len(set(keys)) != len(keys):
                raise invalid("Duplicate blade manifest key")
        raw = yaml.safe_load(source)
    except (yaml.YAMLError, UnicodeError, RecursionError, ValueError, OverflowError):
        raise invalid("Invalid blade YAML") from None
    if isinstance(root, yaml.MappingNode):
        boolean_keys = [key.value for key, _ in root.value if key.tag == "tag:yaml.org,2002:bool"]
        if boolean_keys == ["on"] and "on" not in raw:
            # PyYAML resolves the YAML 1.1 plain key 'on' as a boolean.
            raw["on"] = raw.pop(True)
        elif boolean_keys:
            raise invalid("Blade manifest keys must be unambiguous strings")
    return _normalize(raw, code_digest)


def _yaml_mappings(root: yaml.Node | None) -> Iterator[yaml.MappingNode]:
    pending = [root]
    while pending:
        node = pending.pop()
        if isinstance(node, yaml.MappingNode):
            yield node
            pending.extend(value for _, value in node.value)
        elif isinstance(node, yaml.SequenceNode):
            pending.extend(node.value)


@dataclass(frozen=True, slots=True)
class BladeDescriptor:
    name: str
    entry: str | None
    manifest: FrozenManifest | None = None
    path: Path | None = None


def discover_blades(directories: Iterable[str | Path] = ()) -> tuple[BladeDescriptor, ...]:
    """Inspect wheel entry-point metadata and local YAML with optional adjacent Python."""
    descriptors = [
        BladeDescriptor(entry.name, entry.value)
        for entry in metadata.entry_points(group="looplab.blades")
    ]
    for directory in directories:
        root = Path(directory).resolve(strict=True)
        for path in sorted({*root.rglob("*.yaml"), *root.rglob("*.yml")}):
            if not path.resolve().is_relative_to(root) or not path.is_file():
                continue
            with path.open("rb") as stream:
                manifest = parse_manifest(stream.read(_MAX_MANIFEST_BYTES + 1))
            descriptors.append(BladeDescriptor(
                f"{manifest.blade_id}@{manifest.version}",
                manifest.manifest["implementation"].get("entry"), manifest, path,
            ))
    return tuple(sorted(descriptors, key=lambda row: (row.name, row.entry or "", str(row.path or ""))))


def _assert_acyclic(manifests: Iterable[FrozenManifest]) -> None:
    dependency_graph: dict[str, set[str]] = {}
    event_graph: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for manifest in manifests:
        name = manifest.blade_id
        body = manifest.manifest
        dependency_graph.setdefault(name, set()).update(item["blade"] for item in body["depends_on"])
        blade = ("blade", name)
        event_graph.setdefault(blade, set()).update(("event", event) for event in body["on"]["events"])
        event_graph[blade].update(("blade", dep["blade"]) for dep in body["depends_on"])
        for event in body["emits"]:
            event_graph.setdefault(("event", event), set()).add(blade)
    for name, graph in (("Blade dependency", dependency_graph), ("Blade event", event_graph)):
        try:
            TopologicalSorter(graph).prepare()
        except CycleError:
            raise invalid(f"{name} cycle") from None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS blade_registry_kinds (
    kind_id TEXT PRIMARY KEY, schema_ref TEXT NOT NULL, schema_version INTEGER NOT NULL,
    authority_capable INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS blade_registry_revisions (
    blade_id TEXT NOT NULL, version TEXT NOT NULL, kind_id TEXT NOT NULL REFERENCES blade_registry_kinds,
    manifest_digest TEXT NOT NULL UNIQUE, code_digest TEXT NOT NULL, manifest_json TEXT NOT NULL,
    bundle_sha256 TEXT NOT NULL, lifecycle TEXT NOT NULL, selftest_passed INTEGER NOT NULL DEFAULT 0,
    installed_by TEXT NOT NULL, owner_namespace TEXT NOT NULL, state_since REAL,
    PRIMARY KEY (blade_id, version)
);
CREATE TABLE IF NOT EXISTS blade_registry_studies (
    namespace_id TEXT NOT NULL, study_id TEXT NOT NULL, PRIMARY KEY (namespace_id, study_id)
);
CREATE TABLE IF NOT EXISTS blade_registry_activations (
    namespace_id TEXT NOT NULL, study_id TEXT NOT NULL, protocol_rev INTEGER NOT NULL,
    blade_id TEXT NOT NULL, version TEXT NOT NULL, enforcement TEXT NOT NULL, actor TEXT NOT NULL,
    PRIMARY KEY (namespace_id, study_id, protocol_rev, blade_id),
    FOREIGN KEY (namespace_id, study_id) REFERENCES blade_registry_studies,
    FOREIGN KEY (blade_id, version) REFERENCES blade_registry_revisions
);
CREATE TABLE IF NOT EXISTS blade_registry_evidence (
    blade_id TEXT NOT NULL, version TEXT NOT NULL, phase TEXT NOT NULL, evidence_ref TEXT NOT NULL,
    corpus_ref TEXT NOT NULL, passed INTEGER NOT NULL,
    PRIMARY KEY (blade_id, version, phase, evidence_ref),
    FOREIGN KEY (blade_id, version) REFERENCES blade_registry_revisions
);
CREATE TABLE IF NOT EXISTS blade_registry_activation_history (
    change_id INTEGER PRIMARY KEY,
    namespace_id TEXT NOT NULL, study_id TEXT NOT NULL, protocol_rev INTEGER NOT NULL,
    blade_id TEXT NOT NULL, version TEXT NOT NULL, enforcement TEXT NOT NULL, actor TEXT NOT NULL,
    FOREIGN KEY (namespace_id, study_id) REFERENCES blade_registry_studies,
    FOREIGN KEY (blade_id, version) REFERENCES blade_registry_revisions
);
CREATE TABLE IF NOT EXISTS blade_registry_replay_inputs (
    blade_id TEXT NOT NULL, version TEXT NOT NULL, phase TEXT NOT NULL, identity TEXT NOT NULL,
    PRIMARY KEY (blade_id, version, phase, identity),
    FOREIGN KEY (blade_id, version) REFERENCES blade_registry_revisions
);
CREATE TABLE IF NOT EXISTS blade_registry_utility (
    blade_id TEXT NOT NULL, version TEXT NOT NULL, evidence_ref TEXT NOT NULL, observed_at REAL NOT NULL,
    caught INTEGER NOT NULL, false_alarm INTEGER NOT NULL, labeled INTEGER NOT NULL,
    latency_ms REAL, usd REAL NOT NULL,
    PRIMARY KEY (blade_id, version, evidence_ref),
    FOREIGN KEY (blade_id, version) REFERENCES blade_registry_revisions
);
CREATE INDEX IF NOT EXISTS blade_registry_utility_window ON blade_registry_utility (blade_id, version, observed_at);
CREATE TABLE IF NOT EXISTS blade_registry_timer_windows (
    namespace_id TEXT NOT NULL, study_id TEXT NOT NULL, protocol_rev INTEGER NOT NULL,
    blade_id TEXT NOT NULL, version TEXT NOT NULL, kind TEXT NOT NULL, last_window INTEGER NOT NULL,
    PRIMARY KEY (namespace_id, study_id, protocol_rev, blade_id, version, kind),
    FOREIGN KEY (namespace_id, study_id) REFERENCES blade_registry_studies,
    FOREIGN KEY (blade_id, version) REFERENCES blade_registry_revisions
);
"""


class SQLiteBladeRegistry:
    """Persist immutable bundles, versioned activations and governance evidence.

    The composition root supplies callable adapters and a verified fixture loader.
    Inspecting or installing a descriptor never resolves or imports its entry point.
    Registry tables have their own names so they can coexist with an authority store.
    """

    def __init__(
        self, database: str | Path = ":memory:", *, fixture_loader: FixtureLoader | None = None,
        max_workers: int = 32,
    ) -> None:
        self._fixture_loader = fixture_loader
        self._lock = RLock()
        self._workers = BoundedSemaphore(_integer(max_workers, "max_workers", 1, 512))
        self._runners: dict[BladeSelection, Runner] = {}
        self._running: dict[BladeSelection, int] = {}
        self._manifests: dict[BladeSelection, FrozenManifest] = {}
        with ExitStack() as cleanup:
            self._db = connect_journal(database, isolation_level=None, check_same_thread=False)
            cleanup.callback(self._db.close)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA foreign_keys=ON")
            def bootstrap_registry() -> None:
                self._db.executescript(_SCHEMA)
                with self._write() as db:
                    db.executemany("INSERT OR IGNORE INTO blade_registry_kinds VALUES (?, ?, 1, ?)", (
                        (kind, "looplab.blade/v1", int(kind == "validator"))
                        for kind in ("validator", "cognition", "projector", "publisher", "hook")
                    ))

            retry_sqlite_busy(bootstrap_registry, timeout=15)
            cleanup.pop_all()

    def __enter__(self) -> SQLiteBladeRegistry:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._db:
            retry_sqlite_busy(lambda: self._db.execute("BEGIN IMMEDIATE"), timeout=15)
            yield self._db

    def register_kind(
        self, kind_id: str, schema_ref: str, actor: OwnerGrant, *, schema_version: int = 1,
        authority_capable: bool = False,
    ) -> None:
        require_owner(actor)
        if type(authority_capable) is not bool:
            raise invalid("authority_capable must be a boolean")
        params = (_identifier(kind_id, "kind_id"), _text(schema_ref, "schema_ref"),
                  _integer(schema_version, "schema_version", 1), int(authority_capable))
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO blade_registry_kinds VALUES (?, ?, ?, ?)", params)
            row = db.execute("SELECT * FROM blade_registry_kinds WHERE kind_id=?", (kind_id,)).fetchone()
            if tuple(row) != params:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Blade kind is already registered")

    def install(self, bundle: VerifiedBundle, actor: OwnerGrant) -> BladeRevision:
        require_owner(actor)
        source = bundle.manifest
        manifest = _normalize(source.manifest, source.code_digest)
        if source != manifest:
            raise invalid("Verified bundle does not match the canonical blade manifest")
        bundle_digest = _digest(bundle.bundle_ref.sha256, "Bundle reference")
        selection = BladeSelection(manifest.blade_id, manifest.version)
        with self._write() as db:
            old = self._find_row(selection)
            if old:
                self._owned(selection, actor)
                if old["manifest_digest"] != manifest.manifest_digest or old["bundle_sha256"] != bundle_digest:
                    raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Blade revision is already pinned")
                return self._revision(old)
            kind = db.execute(
                "SELECT authority_capable FROM blade_registry_kinds WHERE kind_id=?", (manifest.kind,),
            ).fetchone()
            if kind is None or manifest.manifest["authority_tier"] == "authority" and not kind[0]:
                raise invalid("The blade kind is unavailable or cannot serve as authority")
            installed = tuple(self._manifest(row) for row in db.execute("SELECT * FROM blade_registry_revisions"))
            _assert_acyclic((*installed, manifest))
            db.execute(
                """INSERT INTO blade_registry_revisions
                   (blade_id, version, kind_id, manifest_digest, code_digest, manifest_json, bundle_sha256,
                    lifecycle, installed_by, owner_namespace) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (manifest.blade_id, manifest.version, manifest.kind, manifest.manifest_digest, manifest.code_digest,
                 _json(manifest.manifest), bundle_digest, manifest.manifest["lifecycle"],
                 actor.access.principal_id, actor.access.namespace_id),
            )
            return self._revision(self._row(selection))

    def _find_row(self, selection: BladeSelection) -> sqlite3.Row | None:
        """Read a revision that may not be installed yet."""
        return self._db.execute(
            "SELECT * FROM blade_registry_revisions WHERE blade_id=? AND version=?",
            (selection.blade_id, selection.version),
        ).fetchone()

    def _row(self, selection: BladeSelection) -> sqlite3.Row:
        """Read an installed revision or raise the protocol error for a missing pin."""
        row = self._find_row(selection)
        if row is None:
            raise invalid("Blade revision is unavailable")
        return row

    def _owned(self, selection: BladeSelection, actor: OwnerGrant) -> sqlite3.Row:
        require_owner(actor)
        row = self._row(selection)
        if row["owner_namespace"] != actor.access.namespace_id:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Blade revision belongs to another namespace")
        return row

    @staticmethod
    def _revision(row: sqlite3.Row) -> BladeRevision:
        return BladeRevision(BladeSelection(row["blade_id"], row["version"]), row["manifest_digest"],
                             row["code_digest"], row["lifecycle"])

    def _manifest(self, row: sqlite3.Row) -> FrozenManifest:
        selection = BladeSelection(row["blade_id"], row["version"])
        if selection not in self._manifests:
            body = json.loads(row["manifest_json"])
            self._manifests[selection] = FrozenManifest(
                selection.blade_id, selection.version, row["kind_id"], row["manifest_digest"], row["code_digest"],
                body["enforcement"], tuple(body["blocks"]), body,
            )
        return self._manifests[selection]

    def resolve(self, selection: BladeSelection) -> FrozenManifest:
        with self._lock:
            if selection in self._manifests:
                return self._manifests[selection]
            return self._manifest(self._row(selection))

    def revision(self, selection: BladeSelection) -> BladeRevision:
        with self._lock:
            return self._revision(self._row(selection))

    def activate(
        self, selection: BladeSelection, policy: PolicySnapshot, actor: OwnerGrant, *, enforcement: str | None = None,
    ) -> FrozenManifest:
        require_owner(actor)
        namespace, study = actor.access.namespace_id, _text(policy.revision.study_id, "study_id")
        protocol_rev = _integer(policy.revision.protocol_rev, "protocol_rev", 1)
        with self._write() as db:
            row = self._owned(selection, actor)
            manifest = self._manifest(row)
            target = manifest.enforcement if enforcement is None else enforcement
            compile_enforcement(target)
            self._check_activation(row, manifest, target)
            current = self._active_rows(namespace, replace(policy, selections=()))
            latest = db.execute(
                """SELECT protocol_rev, version, enforcement FROM blade_registry_activations
                   WHERE namespace_id=? AND study_id=? AND blade_id=?
                   ORDER BY protocol_rev DESC LIMIT 1""", (namespace, study, selection.blade_id),
            ).fetchone()
            if latest is not None and latest[0] > protocol_rev:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Blade activation targets an older protocol")
            if latest is not None and latest[0] == protocol_rev and latest[1] != selection.version:
                raise ProtocolError(
                    ErrorCode.PROTOCOL_REV_CONFLICT, "Changing a pinned blade version requires a new protocol",
                )
            if latest is not None and tuple(latest) == (protocol_rev, selection.version, target):
                return replace(manifest, enforcement=target)
            _assert_acyclic((
                *(self._manifest(active) for active, mode in current if active["blade_id"] != selection.blade_id
                  and mode != "off"),
                *((manifest,) if target != "off" else ()),
            ))
            db.execute("INSERT OR IGNORE INTO blade_registry_studies VALUES (?, ?)", (namespace, study))
            activation = (namespace, study, protocol_rev, selection.blade_id, selection.version,
                          target, actor.access.principal_id)
            db.execute(
                """INSERT INTO blade_registry_activations VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(namespace_id, study_id, protocol_rev, blade_id) DO UPDATE SET
                   enforcement=excluded.enforcement, actor=excluded.actor""",
                activation,
            )
            db.execute("INSERT INTO blade_registry_activation_history VALUES (NULL, ?, ?, ?, ?, ?, ?, ?)", activation)
            return replace(manifest, enforcement=target)

    @staticmethod
    def _check_activation(row: sqlite3.Row, manifest: FrozenManifest, target: str) -> None:
        if target == "off":
            return
        if row["lifecycle"] in {"proposed", "selftested", "retired"}:
            raise invalid("Blade lifecycle does not permit activation")
        if manifest.manifest["authority_tier"] == "authority" and not row["selftest_passed"]:
            raise invalid("Authority blade activation requires passing selftests")
        if row["lifecycle"] == "shadow" and target != "async":
            raise invalid("Shadow blades run in the background")
        if can_block(target) and (not manifest.blocks or manifest.manifest["authority_tier"] != "authority"
                                 or not row["selftest_passed"] or (
            manifest.manifest["origin"]["type"] == "rsi_proposal" and row["lifecycle"] != "blocking"
        )):
            raise invalid("Blocking activation requires passing selftests and authorization for the transition")

    def _active_rows(self, namespace: str, policy: PolicySnapshot) -> tuple[tuple[sqlite3.Row, str], ...]:
        revision = policy.revision
        records = self._db.execute(
            """SELECT r.*, a.enforcement AS active_enforcement FROM blade_registry_activations AS a
               JOIN blade_registry_revisions AS r USING (blade_id, version)
               WHERE a.namespace_id=? AND a.study_id=? AND a.protocol_rev <= ?
               ORDER BY a.protocol_rev DESC, a.blade_id""",
            (namespace, revision.study_id, revision.protocol_rev),
        )
        current: dict[str, tuple[sqlite3.Row, str]] = {}
        for row in records:
            current.setdefault(row["blade_id"], (row, row["active_enforcement"]))
        if policy.selections:
            selected: dict[str, tuple[sqlite3.Row, str]] = {}
            for selection in policy.selections:
                if selection.blade_id in selected:
                    raise invalid("A policy must pin at most one version of a blade")
                row = self._row(selection)
                if row["owner_namespace"] != namespace:
                    raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Blade selection belongs to another namespace")
                prior = current.get(selection.blade_id)
                if prior and prior[0]["version"] == selection.version:
                    selected[selection.blade_id] = prior
                else:
                    # Explicit selections come from a trusted protocol snapshot.
                    mode = self._manifest(row).enforcement
                    if row["lifecycle"] in {"proposed", "selftested", "retired"}:
                        mode = "off"
                    self._check_activation(row, self._manifest(row), mode)
                    selected[selection.blade_id] = (row, mode)
            current = selected
        return tuple(sorted(current.values(), key=lambda record: record[0]["blade_id"]))

    def active(
        self, namespace_id: str, policy: PolicySnapshot, *, include_off: bool = False,
    ) -> tuple[FrozenManifest, ...]:
        with self._lock:
            if policy.revision.blade_manifests:
                pinned = policy.revision.blade_manifests
                return tuple(row for row in pinned if include_off or row.enforcement != "off")
            result = []
            for row, mode in self._active_rows(namespace_id, policy):
                if row["lifecycle"] == "retired":
                    mode = "off"
                if include_off or mode != "off":
                    manifest = self._manifest(row)
                    result.append(replace(manifest, enforcement=mode, manifest={
                        **manifest.manifest, "lifecycle": row["lifecycle"],
                    }))
            return tuple(result)

    def match(self, trigger: Trigger, policy: PolicySnapshot) -> tuple[FrozenManifest, ...]:
        if trigger.study_id != policy.revision.study_id:
            raise invalid("Blade trigger does not belong to the policy study")
        matches = []
        for manifest in self.active(trigger.namespace_id, policy):
            on, scope = manifest.manifest["on"], manifest.manifest["scope"]
            if trigger.event_type in _SCHEDULES:
                if not on.get(_SCHEDULES[trigger.event_type]):
                    continue
                if trigger.context.get("blade_id") not in (None, manifest.blade_id):
                    continue
            elif trigger.event_type not in on["events"]:
                continue
            domain = trigger.context.get("domain")
            subject_kind = trigger.context.get("subject_kind", trigger.event_type.partition(".")[0])
            if "*" not in scope["domains"] and domain not in scope["domains"]:
                continue
            if "*" not in scope["subjects"] and subject_kind not in scope["subjects"]:
                continue
            if ACCELERATOR_GATE in manifest.blocks and (
                trigger.context.get("preset") == "classic-ml-fast"
                or trigger.context.get("accelerator_count") == 0
            ) and can_block(manifest.enforcement):
                blocks = tuple(block for block in manifest.blocks if block != ACCELERATOR_GATE)
                manifest = replace(manifest, blocks=blocks, enforcement=manifest.enforcement if blocks else "async")
            matches.append(manifest)
        return tuple(matches)

    def bind_runner(self, revision: BladeRevision, runner: Runner, actor: OwnerGrant) -> None:
        """Bind an owner-configured adapter to the exact installed revision."""
        with self._lock:
            row = self._owned(revision.selection, actor)
            self._verify_revision(row, revision)
            if revision.selection in self._runners and self._runners[revision.selection] is not runner:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Blade runner is already bound")
            self._runners[revision.selection] = runner

    def has_runner(self, selection: BladeSelection) -> bool:
        """Return whether an executable runner is bound to this installed revision."""
        with self._lock:
            return selection in self._runners

    @staticmethod
    def _verify_revision(row: sqlite3.Row, revision: BladeRevision) -> None:
        if (row["manifest_digest"], row["code_digest"]) != (revision.manifest_digest, revision.code_digest):
            raise invalid("Blade revision does not bind the installed manifest and code")

    def execute(
        self, manifest: FrozenManifest, envelope: TaskEnvelope, *, timeout_s: float | None = None,
    ) -> AcceptanceReceipt:
        """Run an explicit adapter with a bounded wait.

        A timed-out callable keeps its worker slot until it exits. Adapters that
        own processes or remote jobs must enforce their own cancellation.
        """
        selection = BladeSelection(manifest.blade_id, manifest.version)
        with self._lock:
            pinned = self.resolve(selection)
            runner = self._runners.get(selection)
            if runner is None or pinned.manifest_digest != manifest.manifest_digest:
                reason = (
                    f"Blade adapter unavailable for pinned {manifest.blade_id}@{manifest.version}; "
                    "run ll amend to upgrade the study protocol"
                    if runner is None else "Blade adapter unavailable"
                )
                return AcceptanceReceipt(False, retryable=True, reason=reason)
            timeout = pinned.manifest["timeout_s"]
            if timeout_s is not None:
                timeout = min(timeout, timeout_s)
            if timeout <= 0:
                return AcceptanceReceipt(False, retryable=True, reason=_TIMEOUT_REASON)
            running = self._running.get(selection, 0)
            if running >= pinned.manifest["delivery"]["concurrency"] or not self._workers.acquire(False):
                return AcceptanceReceipt(False, retryable=True, reason=_WORKER_CAPACITY_REASON)
            self._running[selection] = running + 1
        future: Future[AcceptanceReceipt] = Future()

        def release_slot() -> None:
            with self._lock:
                self._running[selection] -= 1
                self._workers.release()

        def run() -> None:
            try:
                result = runner(envelope)
                if not isinstance(result, AcceptanceReceipt) or not (
                    type(result.accepted) is bool and type(result.retryable) is bool
                    and type(result.needs_backfill) is bool and type(result.reason) is str
                    and isinstance(result.payload, Mapping)
                    and not (result.accepted and (result.retryable or result.needs_backfill))
                ):
                    result = AcceptanceReceipt(False, retryable=True, reason="Invalid blade receipt")
            except TimeoutError:
                result = AcceptanceReceipt(False, retryable=True, reason=_TIMEOUT_REASON)
            except BaseException:  # noqa: BLE001 — An adapter cannot terminate the dispatcher or strand a worker slot.
                result = AcceptanceReceipt(False, retryable=True, reason="Blade adapter failed")
            finally:
                release_slot()
            future.set_result(result)

        try:
            worker = Thread(target=run, daemon=True, name=f"blade-{manifest.blade_id}")
            worker.start()
        except RuntimeError:
            release_slot()
            return AcceptanceReceipt(False, retryable=True, reason="Blade worker unavailable")
        try:
            result = future.result(timeout)
        except TimeoutError:
            return AcceptanceReceipt(False, retryable=True, reason=_TIMEOUT_REASON)
        usd = result.payload.get("usd", 0)
        if type(usd) not in (int, float) or not 0 <= usd <= 1e12:
            return AcceptanceReceipt(False, needs_backfill=True, reason="Invalid blade cost receipt")
        if usd > pinned.manifest["budget_usd"]:
            return AcceptanceReceipt(
                False, needs_backfill=True, reason="Blade cost exceeds its budget", payload={"usd": usd},
            )
        if result.evidence_ref is not None and (
            type(result.evidence_ref) is not str or not result.evidence_ref.strip()
        ):
            return AcceptanceReceipt(False, retryable=True, reason="Invalid blade evidence reference")
        return result

    def selftest(self, revision: BladeRevision, corpus: FixtureRef) -> TestReport:
        with self._lock:
            self._verify_revision(self._row(revision.selection), revision)
            manifest = self.resolve(revision.selection)
        suites = manifest.manifest["selftest"]
        if self._fixture_loader is None and any("fixture" in case for cases in suites.values() for case in cases):
            raise invalid("No verified selftest fixture loader is configured")
        fixtures = self._fixture_loader(corpus) if self._fixture_loader else {}
        verdicts, inputs = [], []
        for group, cases in suites.items():
            for case in cases:
                context = case.get("input") if "input" in case else fixtures.get(case["fixture"])
                if not isinstance(context, Mapping):
                    raise invalid("Selftest fixture is unavailable")
                fingerprint = content_digest(json.loads(_json(context)))
                inputs.append(f"input:{fingerprint}")
                digest = content_digest((manifest.manifest_digest, corpus.artifact, group, fingerprint))
                envelope = TaskEnvelope(f"selftest:{digest}", digest, 0,
                                        manifest.manifest.get("output_schema_ref", manifest.manifest_digest), context)
                receipt = self.execute(manifest, envelope)
                verdicts.append((digest, not (receipt.retryable or receipt.needs_backfill)
                                 and receipt.accepted == expected_pass(case["expected"])))
        passed = all(result for _, result in verdicts)
        evidence_ref = f"blade-selftest:{content_digest(verdicts)}"
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO blade_registry_evidence VALUES (?, ?, ?, ?, ?, ?)", (
                revision.selection.blade_id, revision.selection.version, "selftest", evidence_ref,
                corpus.artifact.sha256, passed,
            ))
            db.executemany("INSERT OR IGNORE INTO blade_registry_replay_inputs VALUES (?, ?, 'selftest', ?)", (
                (revision.selection.blade_id, revision.selection.version, identity) for identity in inputs
            ))
            if passed:
                db.execute("UPDATE blade_registry_revisions SET selftest_passed=1 WHERE blade_id=? AND version=?",
                           (revision.selection.blade_id, revision.selection.version))
        return TestReport(passed, len(suites["positive"]), len(suites["negative"]), evidence_ref)

    def claim_timer_window(
        self, namespace: str, policy: PolicySnapshot, selection: BladeSelection, kind: str, window: int,
    ) -> int | None:
        """Return the previous delivered watermark once for a newer timer window."""
        revision = policy.revision
        identity = (namespace, revision.study_id, revision.protocol_rev, selection.blade_id, selection.version, kind)
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO blade_registry_studies VALUES (?, ?)", identity[:2])
            previous = db.execute(
                """SELECT last_window FROM blade_registry_timer_windows WHERE namespace_id=? AND study_id=?
                   AND protocol_rev=? AND blade_id=? AND version=? AND kind=?""", identity,
            ).fetchone()
            last = previous[0] if previous is not None else 0
            if window <= last:
                return None
            db.execute(
                """INSERT INTO blade_registry_timer_windows VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(namespace_id, study_id, protocol_rev, blade_id, version, kind)
                   DO UPDATE SET last_window=excluded.last_window""", (*identity, window),
            )
            return last

    def timer_watermark(
        self, namespace: str, policy: PolicySnapshot, selection: BladeSelection, kind: str,
    ) -> int:
        revision = policy.revision
        with self._lock:
            row = self._db.execute("""
                SELECT last_window FROM blade_registry_timer_windows WHERE namespace_id=? AND study_id=?
                AND protocol_rev=? AND blade_id=? AND version=? AND kind=?
            """, (namespace, revision.study_id, revision.protocol_rev, selection.blade_id,
                  selection.version, kind)).fetchone()
        return row[0] if row is not None else 0

    def _record_utility(
        self, selection: BladeSelection, evidence_ref: str, observed_at: float, *,
        caught: bool, false_alarm: bool, labeled: int, latency_ms: float | None, usd: float,
    ) -> None:
        if latency_ms is not None and (not isfinite(latency_ms) or latency_ms < 0):
            raise invalid("Blade latency must be finite and nonnegative")
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO blade_registry_utility VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                selection.blade_id, selection.version, evidence_ref, observed_at,
                caught, false_alarm, labeled, latency_ms, usd,
            ))

    def _advance(
        self, selection: BladeSelection, actor: OwnerGrant, current: str, target: str, now: float,
    ) -> BladeRevision:
        with self._write():
            return self._advance_locked(selection, actor, current, target, now)

    def _advance_locked(
        self, selection: BladeSelection, actor: OwnerGrant, current: str, target: str, now: float,
    ) -> BladeRevision:
        row = self._owned(selection, actor)
        if row["lifecycle"] != current:
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Blade lifecycle changed during review")
        self._db.execute(
            "UPDATE blade_registry_revisions SET lifecycle=?, state_since=? WHERE blade_id=? AND version=?",
            (str(target), now, selection.blade_id, selection.version),
        )
        return self._revision(self._row(selection))

    def _require_fresh_replay(
        self, selection: BladeSelection, phase: str, inputs: tuple[str, ...], event_ids: tuple[str, ...],
    ) -> None:
        with self._lock:
            old = {row[0] for row in self._db.execute(
                "SELECT identity FROM blade_registry_replay_inputs WHERE blade_id=? AND version=? AND phase!=?",
                (selection.blade_id, selection.version, str(phase)),
            )}
            if old.intersection((*inputs, *event_ids)):
                raise invalid("A promotion corpus must be held back from earlier reviews")

    def _save_replay(
        self, selection: BladeSelection, actor: OwnerGrant, current: str, phase: str,
        inputs: tuple[str, ...], event_ids: tuple[str, ...], corpus_ref: str,
        evidence_ref: str, passed: bool, now: float,
    ) -> None:
        with self._write() as db:
            if self._owned(selection, actor)["lifecycle"] != current:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Blade lifecycle changed during replay")
            self._require_fresh_replay(selection, phase, inputs, event_ids)
            db.execute("INSERT OR IGNORE INTO blade_registry_evidence VALUES (?, ?, ?, ?, ?, ?)", (
                selection.blade_id, selection.version, str(phase), evidence_ref, corpus_ref, passed,
            ))
            db.executemany("INSERT OR IGNORE INTO blade_registry_replay_inputs VALUES (?, ?, ?, ?)", (
                (selection.blade_id, selection.version, str(phase), identity) for identity in (*inputs, *event_ids)
            ))
            if passed:
                self._advance_locked(selection, actor, current, phase, now)

    def _retirement_candidates(self, actor: OwnerGrant, cutoff: float) -> tuple[BladeSelection, ...]:
        with self._lock:
            return tuple(BladeSelection(*row) for row in self._db.execute(
                """SELECT blade_id, version FROM blade_registry_revisions
                   WHERE owner_namespace=? AND lifecycle='blocking' AND state_since <= ? ORDER BY blade_id, version""",
                (actor.access.namespace_id, cutoff),
            ))

    def _utility(self, selection: BladeSelection, since: float, until: float) -> tuple[sqlite3.Row, ...]:
        with self._lock:
            return tuple(self._db.execute(
                """SELECT caught, false_alarm, labeled, latency_ms, usd FROM blade_registry_utility
                   WHERE blade_id=? AND version=? AND observed_at BETWEEN ? AND ?
                   ORDER BY observed_at, evidence_ref""",
                (selection.blade_id, selection.version, since, until),
            ))
