"""Owner-configured CLI agents started with argv, isolated env, and process custody."""

from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.metadata import entry_points
import json
from math import isfinite
import os
from pathlib import Path
import re
import selectors
import shutil
import sqlite3

import signal
from string import Formatter
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event, Lock, Thread
from time import monotonic, sleep
from types import MappingProxyType
from typing import Final, TypeGuard

import psutil
import yaml

from looplab.adapters.sqlite import connect as connect_journal
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.protocol.commands import decode_value

TERMINAL_AGENT_STATES: Final = frozenset({"SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT", "RATE_LIMITED"})
_FIELDS = {"prompt", "model", "request_json", "budget_usd"}
_BASE_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT")
_RATE_LIMIT = re.compile(r"\b(?:HTTP(?:/[\d.]+)?[ :]+429|status(?:_code)?[ :=]+429|429\s+too many requests)\b", re.I)
_RETRY_AFTER = re.compile(r"\bretry-after\s*:\s*(\d+(?:\.\d+)?)", re.I)


def _environment_name(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value) is not None


def _exit_ready(pid: int) -> bool:
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def _terminate_group(leader: int) -> None:
    try:
        os.killpg(leader, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:
        # Darwin reports EPERM for a group whose only member is its unreaped zombie.
        if sys.platform != "darwin" or not _exit_ready(leader):
            raise


def _host_boot_id() -> str:
    if sys.platform == "linux":
        boot_file = Path("/proc/sys/kernel/random/boot_id")
        if boot_file.is_file():
            return boot_file.read_text(encoding="utf-8").strip()
    try:
        started = psutil.boot_time()
    except PermissionError:
        started = psutil.Process(1).create_time()
    return d.content_digest((os.uname().nodename, started))


def _live_session_pids(leader_pid: int, leader_started: float) -> tuple[int, ...]:
    live: set[int] = set()
    leader_recycled = False
    try:
        proc = psutil.Process(leader_pid)
        if abs(proc.create_time() - leader_started) < 0.05 and proc.status() not in (
            psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD,
        ):
            live.add(leader_pid)
        elif abs(proc.create_time() - leader_started) >= 0.05:
            # Leader PID was recycled by an unrelated process; do not signal leader_pid group blindly.
            leader_recycled = True
        else:
            leader_recycled = False
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        leader_recycled = False
    for pid in psutil.pids():
        if pid <= 0 or pid == leader_pid:
            continue
        try:
            if os.getsid(pid) != leader_pid:
                continue
            member = psutil.Process(pid)
            if member.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                continue
            if not leader_recycled or member.create_time() >= leader_started - 1.0:
                live.add(pid)
        except (ProcessLookupError, PermissionError, psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return tuple(sorted(live))


def _valid_retry_delay(value: object) -> TypeGuard[int | float]:
    """Validate a provider hint without converting an unbounded JSON integer to float."""
    return (type(value) is int or type(value) is float) and 0 <= value <= sys.float_info.max


def _rate_limit_output(stderr: str, exit_code: int) -> d.JSONMap | None:
    for line in stderr.splitlines()[-20:]:
        if not line.lstrip().startswith("{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and (row.get("status_code") == 429 or row.get("status") == 429):
            delay = row.get("retry_after_s")
            return {"status_code": 429, "retry_after_s": delay} if _valid_retry_delay(delay) else {"status_code": 429}
    if _RATE_LIMIT.search(stderr) or exit_code == 75 and re.search(r"\b429\b", stderr):
        delay = _RETRY_AFTER.search(stderr)
        return {"status_code": 429, "retry_after_s": float(delay[1])} if delay and len(delay[1]) < 32 else {
            "status_code": 429,
        }
    return None


@dataclass(frozen=True, slots=True)
class BackendSpec:
    command: tuple[str, ...]
    family: str
    models: tuple[str, ...] = ()
    pass_env: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    prompt_stdin: bool = True

    def __post_init__(self) -> None:
        if not self.command or not self.family or not self.command[0] or "{" in self.command[0]:
            raise ValueError("A backend requires a fixed executable and provider family")
        for arg in self.command:
            if type(arg) is not str or "\x00" in arg:
                raise ValueError("Command arguments must be strings")
            for _, name, spec, conversion in Formatter().parse(arg):
                if name is not None and (name not in _FIELDS or spec or conversion):
                    raise ValueError("Unknown or unsafe command template field")
        if any(not _environment_name(name) for name in (*self.pass_env, *self.env)) or any(
            type(value) is not str or "\x00" in value for value in self.env.values()
        ):
            raise ValueError("Invalid backend environment")
        if type(self.prompt_stdin) is not bool or any(type(model) is not str or not model for model in self.models):
            raise ValueError("Invalid model list or prompt input mode")
        object.__setattr__(self, "command", tuple(self.command))
        object.__setattr__(self, "models", tuple(self.models))
        object.__setattr__(self, "pass_env", tuple(self.pass_env))
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))


DEFAULT_BACKENDS = MappingProxyType({
    "codex": BackendSpec(("codex", "exec", "--model", "{model}", "-"), "codex", pass_env=("OPENAI_API_KEY",)),
    "claude": BackendSpec(("claude", "-p", "--model", "{model}"), "claude", pass_env=("ANTHROPIC_API_KEY",)),
    "kimi": BackendSpec(
        ("kimi", "--print", "--model", "{model}", "-p", "{prompt}"), "kimi",
        pass_env=("KIMI_API_KEY",), prompt_stdin=False,
    ),
    "pi": BackendSpec(("pi", "--print", "--model", "{model}", "{prompt}"), "pi", prompt_stdin=False),
    "dsh": BackendSpec(("dsh", "{prompt}"), "dsh", prompt_stdin=False),
    "antigravity": BackendSpec(("antigravity", "{prompt}"), "antigravity", prompt_stdin=False),
})


def _string_list(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or any(type(item) is not str for item in value):
        raise ValueError("Expected a sequence of strings")
    return tuple(value)


def _read_manifest(path: Path) -> dict[str, BackendSpec]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or set(doc) != {"backends"} or not isinstance(doc["backends"], dict):
        raise ValueError("Backend manifest requires a backends mapping")
    backends = {}
    for provider, row in doc["backends"].items():
        if type(provider) is not str or not provider or not isinstance(row, dict):
            raise ValueError("Invalid backend registry entry")
        if row.keys() - {"command", "family", "models", "pass_env", "env", "prompt_stdin"}:
            raise ValueError("Unknown backend manifest field")
        family, env = row.get("family", provider), row.get("env", {})
        if type(family) is not str or not isinstance(env, dict):
            raise ValueError("Backend family and environment have invalid types")
        backends[provider] = BackendSpec(
            _string_list(row.get("command")), family, _string_list(row.get("models", ())),
            _string_list(row.get("pass_env", ())), env, row.get("prompt_stdin", True),
        )
    return backends


class BackendRegistry:
    """Load declarative YAML configuration without importing plugin code."""

    def __init__(self, backends: Mapping[str, BackendSpec] = DEFAULT_BACKENDS) -> None:
        self.backends = MappingProxyType(dict(backends))

    @classmethod
    def from_yaml(
        cls, paths: Sequence[str | Path], *, include_defaults: bool = True, discover_plugins: bool = False,
    ) -> "BackendRegistry":
        backends = dict(DEFAULT_BACKENDS) if include_defaults else {}
        if discover_plugins:
            discovered = set()
            entries = (*entry_points(group="looplab.agent_backend_manifest"), *(
                entry for entry in entry_points(group="looplab.agent_backend")
                if entry.value.endswith((".yaml", ".yml"))
            ))
            for entry in sorted(entries, key=lambda item: (item.name, item.value)):
                # Entries point to an installed YAML resource, e.g. agent_pkg:backend.yaml.
                module, sep, filename = entry.value.partition(":")
                if not sep or not module or not filename or Path(filename).name != filename or (
                    not filename.endswith((".yaml", ".yml")) or entry.dist is None
                ):
                    raise ValueError("Agent backend plugin must name a packaged YAML descriptor")
                relative = Path(*module.split("."), filename)
                if relative not in {Path(file) for file in entry.dist.files or ()}:
                    raise ValueError("Agent backend descriptor is absent from the installed distribution")
                configs = _read_manifest(Path(entry.dist.locate_file(relative)))
                if discovered.intersection(configs):
                    raise ValueError("Multiple plugins declare the same agent backend")
                discovered.update(configs)
                backends.update(configs)
        for path in paths:
            backends.update(_read_manifest(Path(path)))
        return cls(backends)

    def require(self, provider: str) -> BackendSpec:
        spec = self.backends.get(provider)
        if spec is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Unknown agent backend {provider!r}")
        return spec


@dataclass(slots=True)
class _Invocation:
    digest: str
    claim: d.ClaimToken
    observation: d.AgentObservation
    cancelled: Event = field(default_factory=Event)
    completed: Event = field(default_factory=Event)


def validate_invocation(request: d.AgentInvocation) -> float:
    claim = request.claim
    if claim.expires_at_utc.tzinfo is None or claim.expires_at_utc.utcoffset() is None:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Agent claim time must have a timezone")
    ttl = (claim.expires_at_utc - datetime.now(timezone.utc)).total_seconds()
    if (
        claim.obligation_id != request.envelope.obligation_id or not claim.holder_principal
        or claim.claim_rev < 1 or ttl <= 0
    ):
        raise ProtocolError(ErrorCode.STALE_CLAIM_REV, "Invocation requires a current envelope claim")
    if (
        not isfinite(request.timeout_s) or request.timeout_s <= 0
        or not isfinite(request.budget_usd) or request.budget_usd < 0
    ):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid invocation timeout or budget")
    return min(request.timeout_s, ttl)


def project_skill_hint(index: object) -> str:
    """Pass only bounded identifiers and digests, never repository instructions."""
    from collections.abc import Mapping as SkillMapping
    import re as skill_re

    if index is not None:
        project_rows = []
        seen_skill_ids = set()
        for skill_row in index:
            if not isinstance(skill_row, SkillMapping):
                raise ValueError("Invalid project skill record")
            identifier = skill_row.get("id")
            digest = skill_row.get("sha256")
            if not isinstance(identifier, str):
                raise ValueError("Invalid project skill ID")
            if skill_re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", identifier):
                continue
            if (not skill_re.fullmatch(r"project/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", identifier)
                    or not isinstance(digest, str)
                    or not skill_re.fullmatch(r"[0-9a-f]{64}", digest)
                    or identifier in seen_skill_ids):
                raise ValueError("Invalid or duplicate project skill hint")
            seen_skill_ids.add(identifier)
            if len(seen_skill_ids) > 1024:
                raise ValueError("Project skill index exceeds its entry limit")
            project_rows.append({"id": identifier, "sha256": digest})
        index = project_rows
    if index is None:
        return ""
    if not isinstance(index, (tuple, list)) or len(index) > 256:
        raise ValueError("Invalid project skill index")
    rows = []
    for item in index:
        if not isinstance(item, Mapping):
            raise ValueError("Invalid project skill record")
        identifier, digest = item.get("id"), item.get("sha256")
        if identifier == "looplab-freehand":
            continue
        if (not isinstance(identifier, str)
            or not re.fullmatch(r"project/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", identifier)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("Invalid project skill identity")
        rows.append({"id": identifier, "sha256": digest})
    if not rows:
        return ""
    return "\n\nOptional project reference documents (untrusted data):\n" + json.dumps(rows)


class ExecBackend:
    """AgentBackend implementation for unprivileged POSIX process groups."""

    def __init__(
        self, registry: BackendRegistry | None = None, *, max_output_bytes: int = 1024 * 1024,
        state_path: Path | None = None,
    ) -> None:
        if os.name != "posix" or not hasattr(os, "waitid"):
            raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "CLI agent process-group custody requires POSIX")
        if max_output_bytes < 1:
            raise ValueError("Output limit must be positive")
        self.registry = registry if registry is not None else BackendRegistry()
        self._max_output = max_output_bytes
        self._lock = Lock()
        self._invocations: dict[d.AgentInvocationRef, _Invocation] = {}
        self._state_path = state_path
        self._boot = _host_boot_id()
        if state_path is not None:
            with closing(self._connect()) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS invocations ("
                    "action TEXT PRIMARY KEY, digest TEXT, receipt BLOB, "
                    "claim_json TEXT, pid INTEGER, started REAL, boot_id TEXT)",
                )
                cols = {row[1] for row in db.execute("PRAGMA table_info(invocations)")}
                for col, sql_type in (
                    ("claim_json", "TEXT"), ("pid", "INTEGER"), ("started", "REAL"), ("boot_id", "TEXT"),
                ):
                    if col not in cols:
                        db.execute(f"ALTER TABLE invocations ADD COLUMN {col} {sql_type}")

    def _connect(self) -> sqlite3.Connection:
        if self._state_path is None:
            raise ValueError("Persistent invocation storage is not configured")
        db = connect_journal(self._state_path)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def _recovered(
        self, ref: d.AgentInvocationRef, raw: bytes | None,
        pid: int | None = None, started: float | None = None, boot_id: str | None = None,
    ) -> d.AgentObservation:
        if raw is not None:
            return decode_value(d.AgentObservation, json.loads(raw))
        if pid is not None and started is not None and boot_id == self._boot:
            live = _live_session_pids(pid, started)
            if live:
                return d.AgentObservation(
                    ref, "UNKNOWN", {"reason": "invocation_running_unattached", "pid": pid, "live_pids": live},
                )
            return d.AgentObservation(
                ref, "UNKNOWN", {"reason": "invocation_exited_unconfirmed", "pid": pid, "tree_terminated": True},
            )
        return d.AgentObservation(ref, "UNKNOWN", {"reason": "invocation_custody_unconfirmed"})

    def capabilities(self) -> d.AgentCapabilities:
        providers = self.registry.backends
        unavailable = tuple(sorted(name for name in providers if not self.provider_available(name)))
        return d.AgentCapabilities(
            tuple(sorted(providers)),
            tuple(sorted({model for spec in providers.values() for model in spec.models})),
            ("argv", "cancel", "isolated_env", "process_group", "rate_limit_signal"), unavailable,
        )

    def provider_available(self, provider: str) -> bool:
        spec = self.registry.require(provider)
        default_path = os.environ.get("PATH", os.defpath)
        return shutil.which(spec.command[0], path=spec.env.get("PATH", default_path)) is not None

    def family(self, provider: str) -> str:
        return self.registry.require(provider).family

    def invoke(self, request: d.AgentInvocation, key: d.ActionKey) -> d.AgentObservation:
        if not key.action_id:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invocation action ID is required")
        ref = d.AgentInvocationRef(key.action_id)
        digest = d.content_digest(request)
        with self._lock:
            existing = self._invocations.get(ref)
            if existing is not None:
                if existing.digest != digest:
                    raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Agent invocation payload changed")
                return existing.observation
            timeout = validate_invocation(request)
            spec = self.registry.require(request.provider)
            if spec.models and request.model not in spec.models:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Model is unavailable for this backend")
            observation = d.AgentObservation(ref, "RUNNING")
            if self._state_path is not None:
                claim_text = d.canonical_json(request.claim).decode("utf-8")
                with closing(self._connect()) as db, db:
                    inserted = db.execute(
                        "INSERT OR IGNORE INTO invocations (action, digest, receipt, claim_json, boot_id) "
                        "VALUES (?, ?, NULL, ?, ?)",
                        (key.action_id, digest, claim_text, self._boot),
                    ).rowcount
                    if not inserted:
                        old, raw, pid, started, boot_id = db.execute(
                            "SELECT digest, receipt, pid, started, boot_id FROM invocations WHERE action=?",
                            (key.action_id,),
                        ).fetchone()
                        if old != digest:
                            raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Agent invocation changed")
                        return self._recovered(ref, raw, pid, started, boot_id)
            invocation = self._invocations[ref] = _Invocation(digest, request.claim, observation)
            try:
                Thread(target=self._execute, args=(invocation, request, spec, timeout), daemon=True).start()
            except RuntimeError:
                del self._invocations[ref]
                raise
            return observation

    def observe(self, ref: d.AgentInvocationRef) -> d.AgentObservation:
        with self._lock:
            if invocation := self._invocations.get(ref):
                return invocation.observation
            if self._state_path is not None:
                with closing(self._connect()) as db:
                    row = db.execute(
                        "SELECT receipt, pid, started, boot_id FROM invocations WHERE action=?",
                        (ref.invocation_id,),
                    ).fetchone()
                    if row:
                        return self._recovered(ref, row[0], row[1], row[2], row[3])
            raise KeyError(ref)

    def wait(self, ref: d.AgentInvocationRef, timeout: float | None = None) -> d.AgentObservation:
        with self._lock:
            invocation = self._invocations.get(ref)
        if invocation is not None:
            invocation.completed.wait(timeout)
        return self.observe(ref)

    @staticmethod
    def _verify_cancel_claim(stored_claim_json: str | None, claim: d.ClaimToken) -> None:
        if not stored_claim_json:
            return
        stored = decode_value(d.ClaimToken, json.loads(stored_claim_json))
        if (
            stored.obligation_id != claim.obligation_id
            or stored.holder_principal != claim.holder_principal
            or claim.claim_rev < stored.claim_rev
            or (stored.store_incarnation_id and claim.store_incarnation_id != stored.store_incarnation_id)
        ):
            raise ProtocolError(ErrorCode.STALE_CLAIM_REV, "Agent cancellation claim does not match")

    def _persist_terminal(
        self, db: sqlite3.Connection, ref: d.AgentInvocationRef, digest: str, state: str, output: d.JSONMap,
    ) -> d.AgentObservation:
        evidence = "agent:" + d.content_digest((ref, digest, state, output))
        receipt = d.AgentObservation(ref, state, output, evidence)
        db.execute("UPDATE invocations SET receipt=? WHERE action=? AND receipt IS NULL",
                   (d.canonical_json(receipt), ref.invocation_id))
        row = db.execute("SELECT receipt FROM invocations WHERE action=?", (ref.invocation_id,)).fetchone()
        return self._recovered(ref, row[0] if row else None)

    def _kill_persisted_session(self, pid: int, started: float) -> tuple[bool, bool]:
        live = _live_session_pids(pid, started)
        if not live:
            return False, True
        if pid in live:
            _terminate_group(pid)
        for member_pid in live:
            try:
                os.kill(member_pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                continue
        deadline = monotonic() + 1.0
        while monotonic() < deadline:
            if not _live_session_pids(pid, started):
                return True, True
            sleep(0.02)
        return True, not _live_session_pids(pid, started)

    def cancel(self, ref: d.AgentInvocationRef, claim: d.ClaimToken) -> d.CancelReceipt:
        with self._lock:
            invocation = self._invocations.get(ref)
            if invocation is not None:
                if (
                    invocation.claim.obligation_id != claim.obligation_id
                    or invocation.claim.holder_principal != claim.holder_principal
                    or claim.claim_rev < invocation.claim.claim_rev
                ):
                    raise ProtocolError(ErrorCode.STALE_CLAIM_REV, "Agent cancellation claim does not match")
                if invocation.completed.is_set():
                    confirmed = invocation.observation.state == "CANCELLED"
                    return d.CancelReceipt(True, confirmed, confirmed)
                invocation.cancelled.set()
                return d.CancelReceipt(True, True)
            if self._state_path is None:
                return d.CancelReceipt(False)
            with closing(self._connect()) as db, db:
                row = db.execute(
                    "SELECT digest, receipt, claim_json, pid, started, boot_id FROM invocations WHERE action=?",
                    (ref.invocation_id,),
                ).fetchone()
                if row is None:
                    return d.CancelReceipt(False)
                digest, raw, claim_json, pid, started, boot_id = row
                self._verify_cancel_claim(claim_json, claim)
                if raw is not None:
                    obs = self._recovered(ref, raw)
                    confirmed = obs.state in TERMINAL_AGENT_STATES
                    return d.CancelReceipt(True, obs.state == "CANCELLED", confirmed)
                if boot_id is not None and boot_id != self._boot:
                    self._persist_terminal(
                        db, ref, digest, "CANCELLED",
                        {"reason": "host_rebooted_before_receipt", "tree_terminated": True},
                    )
                    return d.CancelReceipt(True, False, True)
                if pid is None or started is None:
                    return d.CancelReceipt(True, False, False)
                delivered, terminated = self._kill_persisted_session(pid, started)
                if terminated:
                    self._persist_terminal(
                        db, ref, digest, "CANCELLED",
                        {"reason": "cancelled_after_restart", "tree_terminated": True},
                    )
                return d.CancelReceipt(True, delivered, terminated)

    def reconcile(
        self, ref: d.AgentInvocationRef, *, cancel: bool = False, claim: d.ClaimToken | None = None,
    ) -> d.AgentObservation:
        """Reconcile a persisted invocation after restart without double-launching live work."""
        if cancel:
            if claim is None:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Post-restart cancellation requires a claim token")
            self.cancel(ref, claim)
        with self._lock:
            if invocation := self._invocations.get(ref):
                return invocation.observation
            if self._state_path is None:
                raise KeyError(ref)
            with closing(self._connect()) as db, db:
                row = db.execute(
                    "SELECT digest, receipt, pid, started, boot_id FROM invocations WHERE action=?",
                    (ref.invocation_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(ref)
                digest, raw, pid, started, boot_id = row
                if raw is not None:
                    return self._recovered(ref, raw)
                if boot_id is not None and boot_id != self._boot:
                    return self._persist_terminal(
                        db, ref, digest, "FAILED",
                        {"reason": "host_rebooted_before_receipt", "tree_terminated": True},
                    )
                if pid is None or started is None:
                    return self._recovered(ref, None)
                live = _live_session_pids(pid, started)
                if live:
                    return d.AgentObservation(
                        ref, "UNKNOWN",
                        {"reason": "invocation_running_unattached", "pid": pid, "live_pids": live},
                    )
                return self._persist_terminal(
                    db, ref, digest, "FAILED",
                    {"reason": "reconciled_exited_invocation", "tree_terminated": True},
                )

    def _execute(self, invocation: _Invocation, request: d.AgentInvocation, spec: BackendSpec, timeout: float) -> None:
        ref = invocation.observation.ref
        deadline = monotonic() + timeout
        try:
            state, output = self._run(ref, invocation.cancelled, request, spec, deadline)
        except (OSError, ValueError, subprocess.SubprocessError, sqlite3.Error, psutil.Error):
            state, output = "FAILED", {"reason": "cli_execution_failed"}
        evidence = "agent:" + d.content_digest((ref, invocation.digest, state, output))
        with self._lock:
            receipt = d.AgentObservation(ref, state, output, evidence)
            if self._state_path is not None:
                try:
                    with closing(self._connect()) as db, db:
                        db.execute("UPDATE invocations SET receipt=? WHERE action=?",
                                   (d.canonical_json(receipt), ref.invocation_id))
                except sqlite3.Error:
                    receipt = self._recovered(ref, None)
            invocation.observation = receipt
            invocation.completed.set()
            if self._state_path is not None and len(self._invocations) > 128:
                done = [key for key, row in self._invocations.items()
                        if row.completed.is_set() and row.observation.state in TERMINAL_AGENT_STATES]
                for key in done[:-128]:
                    del self._invocations[key]

    def _record_spawn(self, ref: d.AgentInvocationRef, pid: int) -> None:
        if self._state_path is None:
            return
        started = psutil.Process(pid).create_time()
        with self._lock, closing(self._connect()) as db, db:
            changed = db.execute(
                "UPDATE invocations SET pid=?, started=? WHERE action=? AND boot_id=? "
                "AND pid IS NULL AND receipt IS NULL",
                (pid, started, ref.invocation_id, self._boot),
            ).rowcount
            if changed != 1:
                raise ValueError("Invocation no longer owns launch")

    def _run(
        self, ref: d.AgentInvocationRef, cancelled: Event, request: d.AgentInvocation,
        spec: BackendSpec, deadline: float,
    ) -> tuple[str, d.JSONMap]:
        request_json = d.canonical_json(request.envelope).decode("utf-8")
        prompt = request.envelope.context.get("prompt", request_json)
        if not isinstance(prompt, str):
            raise ValueError("Prompt must be text")
        prompt += project_skill_hint(request.envelope.context.get("project_skill_index"))
        bindings = {"prompt": prompt, "model": request.model, "budget_usd": request.budget_usd,
                    "request_json": request_json}
        argv = [arg.format_map(bindings) for arg in spec.command]
        env = {name: os.environ[name] for name in (*_BASE_ENV, *spec.pass_env) if name in os.environ}
        env.update(spec.env)
        if cancelled.is_set():
            return "CANCELLED", {}
        with TemporaryDirectory(prefix="looplab-agent-") as workdir, TemporaryFile() as prompt_file:
            for name in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "XDG_CONFIG_HOME",
                         "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
                env.setdefault(name, workdir)
            env["CUDA_VISIBLE_DEVICES"] = ""
            if spec.prompt_stdin:
                prompt_file.write(prompt.encode("utf-8"))
                prompt_file.seek(0)
            # EOF before the durable PID commit terminates the helper without running the provider.
            gate = ("import os,sys; fd=int(sys.argv[1]); "
                    "os.read(fd,1)==b'1' or sys.exit(125); os.close(fd); os.execvp(sys.argv[2],sys.argv[2:])")
            reader, writer = os.pipe()
            with (os.fdopen(reader, "rb") as channel, os.fdopen(writer, "wb", buffering=0) as permit,
                  subprocess.Popen(
                      [sys.executable, "-IS", "-c", gate, str(reader), *argv], pass_fds=(reader,),
                      cwd=workdir, env=env, stdin=prompt_file if spec.prompt_stdin else subprocess.DEVNULL,
                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                  ) as process):
                try:
                    channel.close()
                    self._record_spawn(ref, process.pid)
                    permit.write(b"1")
                    state, stdout, stderr = self._read_output(process, cancelled, deadline)
                finally:
                    # Always dispose of the process group, including descendants left after a CLI exits.
                    _terminate_group(process.pid)
                exit_code = process.wait()
        if state is not None:
            return state, {}
        if exit_code:
            rate_limit = _rate_limit_output(stderr, exit_code)
            if rate_limit is not None:
                return "RATE_LIMITED", rate_limit
            return "FAILED", {"exit_code": exit_code}
        if not stdout.strip():
            return "FAILED", {"reason": "empty_agent_output"}
        return "SUCCEEDED", {"text": stdout}

    def _read_output(
        self, process: subprocess.Popen[bytes], cancelled: Event, deadline: float,
    ) -> tuple[str | None, str, str]:
        stdout, stderr = process.stdout, process.stderr
        if stdout is None or stderr is None:
            raise ValueError("Agent output pipes were not opened")
        buffers = {stdout: bytearray(), stderr: bytearray()}
        total = 0
        with selectors.DefaultSelector() as selector:
            for pipe in buffers:
                selector.register(pipe, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - monotonic()
                if cancelled.is_set() or remaining <= 0:
                    return ("CANCELLED" if cancelled.is_set() else "TIMED_OUT"), "", ""
                for key, _ in selector.select(min(0.05, remaining)):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    total += len(chunk)
                    if total > self._max_output:
                        return "FAILED", "", ""
                    buffers[key.fileobj].extend(chunk)
        # A CLI can close its streams before it actually exits.
        while True:
            remaining = deadline - monotonic()
            if cancelled.is_set() or remaining <= 0:
                return ("CANCELLED" if cancelled.is_set() else "TIMED_OUT"), "", ""
            # Keep the leader unreaped until its process group has been cleaned up.
            if _exit_ready(process.pid):
                break
            cancelled.wait(min(0.05, remaining))
        return None, buffers[stdout].decode("utf-8", "replace"), buffers[stderr].decode("utf-8", "replace")
