"""Native CPU worker RPC and opt-in scheduler reconciliation contracts."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from typing import Literal, Protocol

from looplab.core.cluster import (NATIVE_BINDING, MAX_REQUEST, ExecutorOutcomeUnknown,
    canonical, digest, finite_number, normalize_executor, text_assets, validate_binding, validate_receipt)
from looplab.core.envsafe import is_secret_env, validate_env_map
from looplab.core.errors import ConfigRefusal
from looplab.runtime.sandbox import (RunResult, _parse_metric, json_line_extras, json_line_trials,
                                     stdout_extra_metric_channels)


def transport_env():
    # No local harness credentials, settings, private env or candidate-supplied interpreter paths.
    return {k: os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL') if k in os.environ}


class ClusterSandbox:
    requires_native_binding = True

    def __init__(self, config):
        if os.name != 'posix':
            raise ConfigRefusal('cluster stdio transport requires a POSIX client and Linux worker')
        self.config = normalize_executor(config)

    def _rpc(self, request):
        from looplab.runtime.cluster_rpc import exchange
        try:
            reply = json.loads(exchange(self.config['argv'], canonical(request), transport_env(),
                                        self.config['rpc_timeout_seconds']))
        except (ValueError, UnicodeError, RecursionError, subprocess.SubprocessError) as exc:
            raise OSError('executor RPC reply invalid') from exc
        if not isinstance(reply, dict) or reply.get('worker_id') != self.config['worker_id']:
            raise OSError('executor placement identity mismatch')
        return reply

    def run(self, code, workdir, timeout=30., env=None, cancel=None):
        context = NATIVE_BINDING.get()
        if context is None:
            raise ConfigRefusal('cluster execution requires a normally admitted native attempt; unbound probes/confirmations cannot launch')
        binding = validate_binding(context['binding'])
        assets = text_assets(context['assets'])
        if not isinstance(code, str) or len(code.encode('utf-8')) > 128 * 1024 or not finite_number(timeout, .1, 86400):
            raise ConfigRefusal('cluster code or native timeout exceeds the bounded CPU contract')
        clean = dict(env or {})
        if clean.pop('CUDA_VISIBLE_DEVICES', '') not in ('', '-1'):
            raise ConfigRefusal('cluster transport cannot forward a host-local GPU lease')
        clean, error = validate_env_map('cluster evaluation environment', clean)
        if error:
            raise ConfigRefusal(error)
        # Fail on changed staged assets before contacting a worker. Do not walk the local workdir.
        for name, content in assets.items():
            path = Path(workdir) / name
            if any(p.is_symlink() for p in [path, *path.parents[:len(Path(name).parts)]]):
                raise ConfigRefusal('cluster declared input contains a symlink')
            if path.read_bytes() != content.encode('utf-8'):
                raise ConfigRefusal('cluster declared input changed before submission')
        payload = {'v': 1, 'binding': binding, 'code': code, 'assets': assets,
                   'timeout_seconds': float(timeout), 'env': clean}
        payload_sha, job = digest(payload), digest(binding['invocation_id'])
        if cancel is not None and cancel.is_set() and not context.get('reconcile'):
            return RunResult(exit_code=-1, stdout='', stderr='cancelled before cluster submission',
                metric=None, timed_out=False, executor_receipt={'state': 'not_submitted',
                    'binding': binding, 'payload_sha256': payload_sha, 'execution_seconds': 0.,
                    'host': None, 'billing': 'not_invoked'})

        base = {'v': 1, 'worker_id': self.config['worker_id'], 'job_id': job, 'payload_sha256': payload_sha}
        if len(canonical({**base, 'op': 'submit', 'payload': payload})) > MAX_REQUEST:
            raise ConfigRefusal('encoded cluster request exceeds 1MiB; narrow the declared text input before submission')
        receipt = {**base, 'binding': binding, 'state': 'unknown', 'billing': 'unknown',
                   'execution_seconds': None, 'resource_occupancy': 'unknown'}
        # On every retry submit is reconciliation of THIS immutable key; the worker never relaunches it.
        last_reply, submitted, failures = None, False, 0
        if cancel is not None and cancel.is_set() and context.get('reconcile'):
            submitted = True
        stop_at = time.monotonic() + timeout + self.config['rpc_timeout_seconds'] * 2 + 5
        while time.monotonic() < stop_at:
            cancelling = cancel is not None and cancel.is_set()
            op = 'cancel' if cancelling and submitted else ('status' if submitted else 'submit')
            req = {**base, 'op': op}
            if op == 'submit':
                req['payload'] = payload
            try:
                reply = self._rpc(req)
                validate_receipt(reply, self.config['worker_id'], binding,
                    hashlib.sha256(code.encode('utf-8')).hexdigest(),
                    {k: hashlib.sha256(v.encode('utf-8')).hexdigest() for k, v in assets.items()}, None if reply.get('state') == 'conflict' else payload_sha)
                last_reply = reply
                submitted = True
                state = reply.get('state')
                if state == 'finished':
                    result = reply.get('result')
                    tier = result.get('isolation_tier') if isinstance(result, dict) else None
                    if (not isinstance(result, dict) or type(result.get('exit_code')) is not int
                            or type(result.get('timed_out')) is not bool
                            or any(not isinstance(result.get(k), str) or len(result[k].encode('utf-8')) > 256000
                                   for k in ('stdout', 'stderr'))
                            or result.get('metric') is not None and not finite_number(result['metric'], -1e308, 1e308)
                            or tier not in (None, 'unconfined_native_binary', 'cpython_audit_hook', 'landlock_kernel')
                            or not isinstance(reply.get('host'), str) or not reply['host'].strip()
                            or not finite_number(reply.get('execution_seconds'), 0, 86460)):

                        raise OSError('executor terminal result is invalid')
                    # The worker's result is still candidate self-report, with normal metric parsing/trust.
                    from dataclasses import asdict
                    out, timed_out = result['stdout'], result['timed_out']
                    extras = None if timed_out else (json_line_extras(out) or None)
                    res = RunResult(exit_code=result['exit_code'], stdout=out, stderr=result['stderr'],
                        metric=None if timed_out else _parse_metric(out), timed_out=timed_out,
                        isolation_tier=tier,
                        extra_metrics=extras, extra_metrics_provenance=stdout_extra_metric_channels(extras),
                        trials=None if timed_out else json_line_trials(out))
                    if canonical(asdict(res)) != canonical(result) or reply.get('output_sha256') != {
                            k: hashlib.sha256(result[k].encode('utf-8')).hexdigest() for k in ('stdout', 'stderr')}:
                        raise OSError('executor result/captured-output identity mismatch')

                    res.executor_receipt = {k: v for k, v in reply.items() if k != 'result'}
                    Path(workdir, 'cluster-receipt.json').write_bytes(canonical(res.executor_receipt))
                    return res
                if state in ('unknown', 'conflict', 'refused'):
                    raise ExecutorOutcomeUnknown({k: v for k, v in reply.items() if k != 'result'})
                if state not in ('launch_claimed', 'running'):
                    raise OSError('executor receipt state is unsupported')
            except (OSError, ValueError, TypeError, RecursionError):
                # A lost submit reply is not proof of no submission; repeat the SAME immutable key.
                failures += 1
                if failures >= 3:
                    break
            else:
                failures = 0
            time.sleep(self.config['poll_seconds'])
        if last_reply:
            receipt.update({k: v for k, v in last_reply.items() if k != 'result'})
        receipt['state'] = 'unknown'
        receipt['detail'] = 'terminal_receipt_unavailable'
        raise ExecutorOutcomeUnknown(receipt)

    def reconcile_claim(self, claim):
        """Stop/reconcile an obsolete native attempt; never submit a replacement for it."""
        binding = validate_binding(claim['binding'])
        base = {'v': 1, 'worker_id': self.config['worker_id'],
                'job_id': digest(binding['invocation_id'])}
        unknown = {**claim, **base, 'state': 'unknown', 'detail': 'retired_invocation_not_reconciled'}
        deadline = time.monotonic() + self.config['rpc_timeout_seconds'] * 2 + 5
        try:
            reply = self._rpc({**base, 'op': 'inspect'})
            while True:
                validate_receipt(reply, self.config['worker_id'], binding,
                    claim['source_sha256'], claim['input_sha256'])
                unknown = {k: v for k, v in reply.items() if k != 'result'}
                if reply.get('state') == 'finished':
                    if not finite_number(reply.get('execution_seconds'), 0, 86460):
                        raise OSError('retired receipt execution timing invalid')
                    return unknown
                if reply.get('state') not in ('running', 'launch_claimed') or time.monotonic() >= deadline:
                    break
                time.sleep(self.config['poll_seconds'])
                reply = self._rpc({**base, 'op': 'cancel', 'payload_sha256': reply['payload_sha256']})
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            pass
        unknown['state'] = 'unknown'
        raise ExecutorOutcomeUnknown(unknown)


ClusterState = Literal["UNKNOWN", "REFUSED", "PENDING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"]


@dataclass(frozen=True)
class ClusterStatus:
    state: ClusterState
    remote_id: str | None = None


@dataclass(frozen=True)
class ClusterCapabilities:
    scheduler: str
    requires_gang: bool


class ClusterBackend(Protocol):
    """Scheduler placement API. UNKNOWN retains ownership of the invocation key.

    A payload's optional ``env`` declares remote process variables, never a host-local
    GPU lease. Scheduler-owned remote device allocation belongs in the adapter payload.
    """

    def submit(self, invocation_key: str, payload: dict, *, expected_ranks: int = 1) -> ClusterStatus: ...
    def reconcile(self, invocation_key: str) -> ClusterStatus: ...
    def cancel(self, invocation_key: str) -> ClusterStatus: ...
    def capabilities(self) -> ClusterCapabilities: ...


@dataclass(frozen=True)
class SchedulerObservation:
    invocation_key: str
    remote_id: str
    state: str
    gang_controller: bool | None = None
    admitted_ranks: frozenset[int] = frozenset()
    gang_stalled: bool = False


class SchedulerTransport(Protocol):
    """Trusted adapter for a single scheduler scope; transport failures use OSError or SubprocessError.

    observe reads the exact Slurm allocation (not a sacct job step) or Kubernetes object.
    With an unknown remote ID it must find exactly one object bound to the invocation
    key or return None. cancel must conditionally target that same binding, including
    Kubernetes UID preconditions. For require_gang=True, submit must use scheduler-side
    enforcement that blocks every rank until all expected ranks are admitted, or refuse
    before creating an object. A client-side observation alone cannot provide this gate.
    For a partial Kubernetes gang, observe reports gang_stalled once the admission
    deadline expires, using scheduler-side evidence.
    """

    def submit(self, invocation_key: str, payload: dict, *, expected_ranks: int,
               require_gang: bool) -> SchedulerObservation | None: ...
    def observe(self, invocation_key: str, remote_id: str | None) -> SchedulerObservation | None: ...
    def cancel(self, invocation_key: str, remote_id: str) -> None: ...
    def gang_available(self) -> bool: ...


_HOST_GPU_MASK_VARS = (
    "CUDA_VISIBLE_DEVICES",
    "NVIDIA_VISIBLE_DEVICES",
    "ROCR_VISIBLE_DEVICES",
    "HIP_VISIBLE_DEVICES",
)
_FORBIDDEN_GPU_LEASE_KEYS = ("gpu_lease", "local_gpu_lease", "host_gpu_uuids")


def _validate_env_dict_no_gpu_lease(where: str, mapping: dict) -> None:
    clean = {}
    for raw_key, raw_val in mapping.items():
        if not isinstance(raw_key, str):
            raise ValueError(f"{where} keys must be strings")
        key = raw_key.strip()
        if key in _HOST_GPU_MASK_VARS:
            if raw_val not in ("", "-1"):
                raise ValueError("cluster scheduler payload cannot forward a host-local GPU lease")
            continue
        clean[raw_key] = raw_val
    _, environment_error = validate_env_map(where, clean)
    if environment_error:
        raise ValueError(environment_error)


def _validate_scheduler_payload(payload: dict) -> bytes:
    if "env" in payload:
        top_env = payload["env"]
        if not isinstance(top_env, dict):
            raise ValueError("cluster scheduler payload environment must be an object")
        _validate_env_dict_no_gpu_lease("cluster scheduler payload environment", top_env)

    stack: list[tuple[object, int]] = [(payload, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > 64:
            raise ValueError("cluster scheduler payload exceeds maximum nesting depth")
        if isinstance(node, dict):
            for key, val in node.items():
                if not isinstance(key, str):
                    raise ValueError("cluster scheduler payload keys must be strings")
                if key in _FORBIDDEN_GPU_LEASE_KEYS:
                    raise ValueError("cluster scheduler payload cannot forward a host-local GPU lease")
                if key in ("env", "environment") and not (depth == 1 and key == "env"):
                    if isinstance(val, dict):
                        _validate_env_dict_no_gpu_lease("cluster scheduler payload environment", val)
                    elif isinstance(val, list):
                        for item in val:
                            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                                raise ValueError("cluster container env entries require a string name")
                            nm = item["name"].strip()
                            ev_val = item.get("value", "")
                            if nm in _HOST_GPU_MASK_VARS:
                                if "valueFrom" in item or ev_val not in ("", "-1"):
                                    raise ValueError(
                                        "cluster scheduler payload cannot forward a host-local GPU lease"
                                    )
                            elif nm.startswith("LOOPLAB_"):
                                raise ValueError(
                                    "cluster scheduler payload cannot forward LoopLab engine environment"
                                )
                            elif is_secret_env(nm, str(ev_val or "")):
                                raise ValueError(
                                    f"cluster scheduler payload environment may not declare secret {nm!r}"
                                )
                    else:
                        raise ValueError("cluster scheduler payload environment must be an object")
                if isinstance(val, (dict, list)):
                    stack.append((val, depth + 1))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append((item, depth + 1))

    try:
        return canonical(payload)
    except (TypeError, ValueError, OverflowError, RecursionError, UnicodeError) as exc:
        raise ValueError(f"cluster scheduler payload must be canonical JSON: {exc}") from exc


class _SchedulerBackend:
    """Reference reconcilers share one durable DB across clients of the same scheduler scope.

    Keep the DB on storage with SQLite locking and durability guarantees. A crash
    after committing intent but before submit leaves UNKNOWN, even if no job exists.
    There is no automatic expiry, deletion or re-submit of that intent.
    """

    _capabilities: ClusterCapabilities

    def __init__(self, transport: SchedulerTransport, journal: Path, *, scheduler_scope: str):
        if not isinstance(scheduler_scope, str) or not scheduler_scope.strip():
            raise ValueError("scheduler_scope must identify the scheduler endpoint and namespace")
        self._transport = transport
        self._journal = Path(journal).resolve()
        self._scope = digest([self.capabilities().scheduler, scheduler_scope])
        with closing(sqlite3.connect(self._journal)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS cluster_invocations (
                    invocation_key TEXT PRIMARY KEY NOT NULL,
                    scope TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL,
                    expected_ranks INTEGER NOT NULL,
                    remote_id TEXT,
                    refused INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (scope, remote_id)
                )
            """)

    def capabilities(self) -> ClusterCapabilities:
        return self._capabilities

    def submit(self, invocation_key: str, payload: dict, *, expected_ranks: int = 1) -> ClusterStatus:
        if (not isinstance(invocation_key, str) or not invocation_key.strip()
                or not isinstance(payload, dict) or type(expected_ranks) is not int
                or not 1 <= expected_ranks <= 2**31 - 1):
            raise ValueError("submit requires an invocation key, object payload and positive rank count")
        request = _validate_scheduler_payload(payload)
        request_sha = hashlib.sha256(request).hexdigest()
        with closing(sqlite3.connect(self._journal)) as db, db:
            claimed = db.execute(
                "INSERT INTO cluster_invocations "
                "(invocation_key, scope, request_sha256, expected_ranks) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(invocation_key) DO NOTHING",
                (invocation_key, self._scope, request_sha, expected_ranks),
            ).rowcount == 1
            if not claimed:
                existing = db.execute(
                    "SELECT scope, request_sha256, expected_ranks FROM cluster_invocations "
                    "WHERE invocation_key = ?", (invocation_key,),
                ).fetchone()
                if existing != (self._scope, request_sha, expected_ranks):
                    return ClusterStatus("REFUSED")

        # Commit before the first scheduler call. Only this caller may issue it.
        if not claimed:
            return self.reconcile(invocation_key)
        require_gang = self.capabilities().requires_gang
        try:
            if require_gang and self._transport.gang_available() is not True:
                with closing(sqlite3.connect(self._journal)) as db, db:
                    db.execute("UPDATE cluster_invocations SET refused = 1 WHERE invocation_key = ?",
                               (invocation_key,))
                return ClusterStatus("REFUSED")
            observation = self._transport.submit(
                invocation_key, json.loads(request), expected_ranks=expected_ranks,
                require_gang=require_gang,
            )
        except (OSError, subprocess.SubprocessError):
            return ClusterStatus("UNKNOWN")
        return self._accept(invocation_key, None, expected_ranks, observation)

    def reconcile(self, invocation_key: str) -> ClusterStatus:
        if not isinstance(invocation_key, str) or not invocation_key.strip():
            raise ValueError("reconcile requires a non-empty invocation key")
        with closing(sqlite3.connect(self._journal)) as db:
            row = db.execute(
                "SELECT expected_ranks, remote_id, refused FROM cluster_invocations "
                "WHERE invocation_key = ? AND scope = ?", (invocation_key, self._scope),
            ).fetchone()
        if row is None:
            return ClusterStatus("UNKNOWN")
        expected_ranks, remote_id, refused = row
        if refused:
            return ClusterStatus("REFUSED")
        try:
            observation = self._transport.observe(invocation_key, remote_id)
        except (OSError, subprocess.SubprocessError):
            return ClusterStatus("UNKNOWN", remote_id)
        return self._accept(invocation_key, remote_id, expected_ranks, observation)

    def cancel(self, invocation_key: str) -> ClusterStatus:
        status = self.reconcile(invocation_key)
        if status.state not in ("PENDING", "RUNNING", "UNKNOWN") or status.remote_id is None:
            return status
        try:
            self._transport.cancel(invocation_key, status.remote_id)
        except (OSError, subprocess.SubprocessError):
            return ClusterStatus("UNKNOWN", status.remote_id)
        return self.reconcile(invocation_key)

    def _accept(self, invocation_key, remote_id, expected_ranks, observed) -> ClusterStatus:
        if (not isinstance(observed, SchedulerObservation)
                or observed.invocation_key != invocation_key
                or not isinstance(observed.remote_id, str)
                or not self._remote_id_pattern.fullmatch(observed.remote_id)
                or remote_id is not None and observed.remote_id != remote_id):
            return ClusterStatus("UNKNOWN", remote_id)
        # Compare-and-set also fences a poll racing the first submit reply. A remote
        # identity cannot belong to two invocation keys in the same scheduler scope.
        with closing(sqlite3.connect(self._journal)) as db, db:
            changed = db.execute(
                "UPDATE OR IGNORE cluster_invocations SET remote_id = ? "
                "WHERE invocation_key = ? AND scope = ? AND refused = 0 "
                "AND (remote_id IS NULL OR remote_id = ?)",
                (observed.remote_id, invocation_key, self._scope, observed.remote_id),
            ).rowcount
        if changed != 1:
            return ClusterStatus("UNKNOWN", remote_id)
        return ClusterStatus(self._state(observed, expected_ranks), observed.remote_id)


class SlurmBackend(_SchedulerBackend):
    """One sbatch per invocation; consume sacct states as authoritative observations."""

    _capabilities = ClusterCapabilities("slurm", requires_gang=False)
    _remote_id_pattern = re.compile(r"[1-9][0-9]*")
    _states = {
        "PENDING": "PENDING", "CONFIGURING": "PENDING",
        "RUNNING": "RUNNING", "COMPLETING": "RUNNING",
        "COMPLETED": "SUCCEEDED", "CANCELLED": "CANCELLED",
        "FAILED": "FAILED", "TIMEOUT": "FAILED", "NODE_FAIL": "FAILED",
        "OUT_OF_MEMORY": "FAILED", "PREEMPTED": "FAILED", "BOOT_FAIL": "FAILED",
        "DEADLINE": "FAILED",
    }

    def _state(self, observed, expected_ranks) -> ClusterState:
        if isinstance(observed.state, str):
            if re.fullmatch(r"CANCELLED by [0-9]+", observed.state):
                return "CANCELLED"
            return self._states.get(observed.state, "UNKNOWN")
        return "UNKNOWN"


class KubernetesBackend(_SchedulerBackend):
    """Pin the object UID and accept execution only with a complete gang admission."""

    _capabilities = ClusterCapabilities("kubernetes", requires_gang=True)
    _remote_id_pattern = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}")

    def _state(self, observed, expected_ranks) -> ClusterState:
        if observed.state in ("FAILED", "CANCELLED"):
            return observed.state
        if observed.gang_controller is not True or observed.gang_stalled is not False:
            return "UNKNOWN"
        ranks = observed.admitted_ranks
        if (not isinstance(ranks, frozenset)
                or any(type(rank) is not int or not 0 <= rank < expected_ranks for rank in ranks)):
            return "UNKNOWN"
        if observed.state == "PENDING":
            return "PENDING"
        if observed.state in ("RUNNING", "SUCCEEDED") and len(ranks) == expected_ranks:
            return observed.state
        return "UNKNOWN"
