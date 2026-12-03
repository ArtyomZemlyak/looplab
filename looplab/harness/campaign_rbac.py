"""Campaign-level Role-Based Access Control (RBAC), Budget Ledger, and Next-Step Queue.

Separates credentials and capabilities across three campaign principals:
- ``director``: manages campaign GPU-hour budget, approves/enqueues CPU-prepared next steps,
  reads telemetry and audits; does not execute GPU attempts directly when sole-executor discipline
  is active.
- ``sole_gpu_executor``: owns GPU attempt execution, claims and dispatches prepared queue items
  upon device release, reconciles unsettled attempts, and records attempt-bound GPU telemetry.
- ``cpu_auditor``: reads redacted campaign progress/metrics, authors CPU reviews and validates
  candidate specs, and is strictly denied GPU launch, queue dispatch, and raw credential visibility.

Self-declared headers or role strings without a matching cryptographic token are rejected fail-closed.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import time
import uuid
from pathlib import Path

from looplab.core.jsonutil import strict_json_loads
from looplab.core.attempt_identity import redact_argv
from looplab.core.atomicio import atomic_write_text
from looplab.core.envsafe import is_secret_env
from looplab.core.errors import ConfigRefusal
from looplab.core.redact import redact_output_tail
from looplab.events.eventstore import interprocess_lock
from looplab.harness.external_attempts import (
    ExternalAttemptRefusal,
    _digest,
    _gpu_request,
    _open_contained_attempts_dir,
    _pid_alive,
    _profile,
    _read as _read_attempt_receipt,
    process_start_time,
    wrap_cli_telemetry_inputs,
    wrap_command,
)

CAMPAIGN_ROLES = ("director", "sole_gpu_executor", "cpu_auditor")
ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "director": frozenset({
        "manage_budget",
        "enqueue_prepared_step",
        "submit_cpu_audit",
        "read_campaign",
    }),
    "sole_gpu_executor": frozenset({
        "launch_gpu",
        "enqueue_prepared_step",
        "dispatch_prepared_step",
        "read_campaign",
    }),
    "cpu_auditor": frozenset({
        "submit_cpu_audit",
        "prepare_cpu_spec",
        "read_campaign",
    }),
}
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_CRED_TOKEN_RE = re.compile(r"\{credential:([A-Za-z0-9_.-]{1,64})\}")

_PUBLIC_ITEM_FIELDS = (
    "step_id",
    "name",
    "argv",
    "gpus",
    "profile",
    "cwd",
    "reserved_gpu_hours",
    "actual_gpu_hours",
    "quarantine_overrun_gpu_hours",
    "cpu_validation_receipt",
    "enqueued_by",
    "enqueued_at",
    "idempotency_key",
    "request_digest",
    "launch_mode",
    "status",
    "attempt_status",
    "lease_released",
    "refusal_code",
    "finished_at",
    "stage",
)
_ACTIVE_RESERVATION_STATUSES = frozenset({"queued", "claiming", "settlement_pending"})


class CampaignRbacRefusal(ConfigRefusal):
    """Deliberate refusal when campaign role credentials or queue budget invariants fail."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def hash_role_token(token: str) -> str:
    if not isinstance(token, str) or len(token.strip()) < 8:
        raise CampaignRbacRefusal("credential_invalid", "role token must be at least 8 characters")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _session_identity(session_id: str | None, authority_epoch: int | None) -> dict:
    if (not isinstance(session_id, str) or not _ID_RE.fullmatch(session_id)
            or type(authority_epoch) is not int or authority_epoch < 1):
        raise CampaignRbacRefusal("executor_identity_invalid", "executor session and positive epoch required")
    return {"session_id": session_id, "authority_epoch": authority_epoch}


def create_campaign_policy(
    path: Path,
    *,
    role_tokens: dict[str, str | dict],
    budget_gpu_hours: float,
) -> dict:
    """Persist a campaign RBAC & GPU-hour budget policy with SHA-256 token digests only."""
    if (type(budget_gpu_hours) not in (int, float) or isinstance(budget_gpu_hours, bool)
            or not math.isfinite(budget_gpu_hours) or budget_gpu_hours < 0):
        raise CampaignRbacRefusal("budget_invalid", "budget_gpu_hours must be a non-negative finite number")
    if not isinstance(role_tokens, dict) or not role_tokens:
        raise CampaignRbacRefusal("policy_invalid", "role_tokens mapping is required")
    principals = {}
    for principal_id, spec in role_tokens.items():
        if isinstance(spec, dict):
            role, token = spec.get("role"), spec.get("token")
        else:
            role, token = principal_id, spec
        if (not isinstance(principal_id, str) or not _ID_RE.fullmatch(principal_id)
                or role not in CAMPAIGN_ROLES):
            raise CampaignRbacRefusal("policy_invalid", f"invalid campaign principal {principal_id!r}")
        principals[principal_id] = {
            "role": role,
            "token_sha256": hash_role_token(token),
        }
        if isinstance(spec, dict) and ("session_id" in spec or "authority_epoch" in spec):
            if role != "sole_gpu_executor":
                raise CampaignRbacRefusal("policy_invalid", "only the GPU executor can bind a session")
            principals[principal_id].update(_session_identity(spec.get("session_id"), spec.get("authority_epoch")))
    executors = [entry for entry in principals.values() if entry["role"] == "sole_gpu_executor"]
    if any("session_id" in entry for entry in executors) and len(executors) != 1:
        raise CampaignRbacRefusal("policy_invalid", "session-bound campaigns require exactly one executor")
    if len({entry["token_sha256"] for entry in principals.values()}) != len(principals):
        raise CampaignRbacRefusal("policy_invalid", "campaign principals must have distinct tokens")
    policy = {
        "version": 1,
        "budget_gpu_hours": float(budget_gpu_hours),
        "principals": principals,
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with interprocess_lock(_authority_lock(path), required=True):
        if path.exists():
            previous = json.loads(path.read_text(encoding="utf-8"))
            if any("authority_epoch" in entry for entry in previous["principals"].values()):
                raise CampaignRbacRefusal("policy_invalid", "use executor handoff to change a bound policy")
        atomic_write_text(path, json.dumps(policy, sort_keys=True), mode=0o600)
    return policy


def _authority_lock(path: Path) -> Path:
    path = path.resolve()
    return path.with_name(path.name + ".authority.lock")


def authenticate_campaign_action(
    policy_or_path: dict | Path,
    *,
    action: str,
    token: str | None = None,
    declared_role_header: str | None = None,
    session_id: str | None = None,
    authority_epoch: int | None = None,
) -> dict:
    """Authenticate caller token against campaign policy and verify permission for ``action``.

    ``declared_role_header`` alone is NEVER accepted without a valid matching token, and a header
    claiming higher privileges than the token's bound role is rejected fail-closed.
    """
    if isinstance(policy_or_path, dict):
        policy = policy_or_path
    else:
        try:
            policy = strict_json_loads(Path(policy_or_path).read_bytes())
        except (OSError, ValueError, RecursionError) as exc:
            raise CampaignRbacRefusal("policy_unavailable", f"cannot read campaign policy: {exc}") from exc
    if not isinstance(policy, dict) or policy.get("version") != 1 or not isinstance(policy.get("principals"), dict):
        raise CampaignRbacRefusal("policy_invalid", "invalid campaign policy schema")
    if not isinstance(token, str) or not token.strip():
        raise CampaignRbacRefusal(
            "credential_required",
            "campaign action requires a verified role token; self-declared role headers carry no authority",
        )
    supplied_sha = hashlib.sha256(token.encode("utf-8")).hexdigest()
    matched_id = None
    matched_role = None
    for pid, entry in policy["principals"].items():
        if not isinstance(entry, dict):
            raise CampaignRbacRefusal("policy_invalid", "invalid campaign principal")
        expected_sha = entry.get("token_sha256", "")
        if isinstance(expected_sha, str) and hmac.compare_digest(supplied_sha, expected_sha):
            matched_id = pid
            matched_role = entry.get("role")
            break
    if not isinstance(matched_role, str) or matched_role not in CAMPAIGN_ROLES:
        raise CampaignRbacRefusal("credential_invalid", "supplied campaign token matches no principal")
    if declared_role_header is not None and declared_role_header != matched_role:
        raise CampaignRbacRefusal(
            "role_escalation_refused",
            f"declared role {declared_role_header!r} disagrees with authenticated role {matched_role!r}",
        )
    allowed = ROLE_PERMISSIONS[matched_role]
    if action not in allowed:
        raise CampaignRbacRefusal(
            "role_forbidden",
            f"role {matched_role!r} ({matched_id}) is not permitted to perform {action!r}",
        )
    identity = {}
    if action in ("launch_gpu", "dispatch_prepared_step"):
        entry = policy["principals"][matched_id]
        if "session_id" in entry or "authority_epoch" in entry:
            identity = _session_identity(session_id, authority_epoch)
            if any(entry.get(key) != value for key, value in identity.items()):
                raise CampaignRbacRefusal("executor_authority_stale", "executor session or epoch is stale")
        elif session_id is not None or authority_epoch is not None:
            raise CampaignRbacRefusal("executor_identity_invalid", "campaign has no bound executor session")
    return {"principal_id": matched_id, "role": matched_role, "action": action, **identity}


def _validate_credential_refs(credential_refs: dict[str, str] | None) -> dict[str, str]:
    if credential_refs is None:
        return {}
    if not isinstance(credential_refs, dict):
        raise CampaignRbacRefusal("credential_ref_invalid", "credential_refs must be a mapping")
    cleaned: dict[str, str] = {}
    for ref_key, env_name in credential_refs.items():
        if not isinstance(ref_key, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", ref_key):
            raise CampaignRbacRefusal("credential_ref_invalid", f"invalid credential_ref key {ref_key!r}")
        if (not isinstance(env_name, str) or not _ENV_NAME_RE.fullmatch(env_name)
                or is_secret_env("", env_name)):
            raise CampaignRbacRefusal(
                "credential_ref_invalid",
                f"credential_ref {ref_key!r} must name an executor environment variable, not a secret value",
            )
        cleaned[ref_key] = env_name
    return cleaned


def _ensure_no_raw_secrets_in_argv(argv: list[str], credential_refs: dict[str, str], env) -> None:
    """Refuse persisting raw credentials in durable queue state; allow only declared `{credential:k}` refs."""
    probe: list[str] = []
    skip_flag_check_idx: set[int] = set()
    for idx, arg in enumerate(argv):
        refs = _CRED_TOKEN_RE.findall(arg)
        if refs:
            unknown = [r for r in refs if r not in credential_refs]
            if unknown:
                raise CampaignRbacRefusal(
                    "credential_ref_invalid",
                    f"argv references undeclared credential_refs: {unknown}",
                )
            replaced = _CRED_TOKEN_RE.sub("CRED_REF_PLACEHOLDER", arg)
            if replaced == "CRED_REF_PLACEHOLDER":
                skip_flag_check_idx.add(idx)
                probe.append("CRED_REF_PLACEHOLDER")
            elif "=" in arg and arg.partition("=")[2] != "" and _CRED_TOKEN_RE.fullmatch(arg.partition("=")[2]):
                skip_flag_check_idx.add(idx)
                probe.append("plain_arg=CRED_REF_PLACEHOLDER")
            else:
                probe.append(replaced)
        else:
            probe.append(arg)

    # Check if any non-placeholder argument carries a raw secret flag value or high-entropy secret.
    sanitized_probe = []
    for idx, arg in enumerate(probe):
        if idx in skip_flag_check_idx:
            # Neutralize preceding secret-named flag (e.g. `--api-key {credential:k}`) ONLY when the
            # value is an explicit executor-resolved `{credential:k}` reference!
            if idx > 0 and sanitized_probe and sanitized_probe[-1].startswith("-"):
                sanitized_probe[-1] = "--ref-flag"
            sanitized_probe.append("safe_ref_token")
        else:
            sanitized_probe.append(arg)
    if redact_argv(sanitized_probe, env) != sanitized_probe:
        raise CampaignRbacRefusal(
            "secret_argv_forbidden",
            "raw secret values in queued/campaign argv are forbidden; pass `{credential:<name>}` "
            "with `credential_refs` so secrets resolve only inside the executor context",
        )


def _resolve_executor_argv(
    argv: list[str], credential_refs: dict[str, str] | None, executor_env: dict[str, str]
) -> list[str]:
    refs = credential_refs or {}
    if not refs:
        return list(argv)
    resolved: list[str] = []
    for arg in argv:
        def _sub(match: re.Match) -> str:
            key = match.group(1)
            env_name = refs.get(key)
            if not env_name or not executor_env.get(env_name):
                raise CampaignRbacRefusal(
                    "credential_ref_unresolved",
                    f"executor environment does not provide credential_ref {key!r} ({env_name!r})",
                )
            return str(executor_env[env_name])

        resolved.append(_CRED_TOKEN_RE.sub(_sub, arg))
    return resolved


def _public_item(item: dict) -> dict:
    """Return an allowlisted, redacted projection safe for `cpu_auditor` and durable snapshots."""
    raw_argv = [
        _CRED_TOKEN_RE.sub("***", str(a))
        for a in (item.get("argv") or [])
    ]
    safe_argv = redact_argv(raw_argv, os.environ)
    out = {k: item.get(k) for k in _PUBLIC_ITEM_FIELDS if k in item}
    out["argv"] = safe_argv
    if isinstance(out.get("cwd"), str):
        out["cwd"] = redact_output_tail(out["cwd"], entropy=True, env=os.environ)
    return out


def _requested_gpu_count(gpus: str, allocator_factory=None) -> int:
    try:
        req = _gpu_request(gpus)
    except ExternalAttemptRefusal as exc:
        raise CampaignRbacRefusal(exc.code, str(exc)) from exc
    if req is None:
        return 0
    if "count" in req:
        return int(req["count"])
    if "devices" in req:
        return len(req["devices"])
    if req.get("all"):
        if allocator_factory is not None:
            from looplab.engine.resources import default_gpu_host_lease_path
            alloc = allocator_factory(default_gpu_host_lease_path())
            if len(alloc.inventory) > 0:
                return len(alloc.inventory)
        raise CampaignRbacRefusal(
            "gpu_spec_ambiguous",
            "campaign budget enforcement requires an explicit GPU count or visible inventory for gpus='all'",
        )
    return 1


def _is_receipt_settled(receipt: dict, *, want_gpu: bool) -> bool:
    if not isinstance(receipt, dict):
        return False
    if receipt.get("status") not in ("succeeded", "failed"):
        return False
    if want_gpu:
        if "lease_released" in receipt and receipt.get("lease_released") is not True:
            return False
        measured = receipt.get("gpu_hours")
        if not (type(measured) in (int, float) and not isinstance(measured, bool)
                and math.isfinite(measured) and measured >= 0):
            return False
    return True


class CampaignNextStepQueue:
    """Durable, budget-enforcing campaign ledger & queue across direct and queued GPU launches."""

    def __init__(self, campaign_dir: Path, *, policy_path: Path | None = None):
        self.campaign_dir = Path(campaign_dir)
        self.policy_path = Path(policy_path) if policy_path is not None else (self.campaign_dir / "campaign_policy.json")
        self.state_path = self.campaign_dir / "next_step_queue.json"
        self.lock_path = self.campaign_dir / "next_step_queue.lock"
        self.profiles_dir = self.campaign_dir / ".profiles"

    def handoff_executor(
        self, *, token: str, principal_id: str, expected_epoch: int,
        session_id: str, new_token: str,
    ) -> dict:
        """Rotate session credentials with a director-authorized epoch compare-and-swap."""
        identity = _session_identity(session_id, expected_epoch)
        digest = hash_role_token(new_token)
        with interprocess_lock(_authority_lock(self.policy_path), required=True):
            policy = self._load_policy()
            authenticate_campaign_action(policy, token=token, action="manage_budget")
            entry = policy["principals"].get(principal_id, {})
            if entry.get("role") != "sole_gpu_executor" or entry.get("authority_epoch") != expected_epoch:
                raise CampaignRbacRefusal("executor_authority_stale", "executor principal or epoch changed")
            if entry.get("session_id") == session_id:
                raise CampaignRbacRefusal("executor_self_handoff", "handoff requires a different session")
            if any(value["token_sha256"] == digest for value in policy["principals"].values()):
                raise CampaignRbacRefusal("credential_invalid", "handoff requires a distinct new token")
            identity["authority_epoch"] += 1
            entry.update(identity, token_sha256=digest)
            atomic_write_text(self.policy_path, json.dumps(policy, sort_keys=True), mode=0o600)
        return {"principal_id": principal_id, **identity}

    def _fence_allocator(self, authorize, factory):
        from looplab.engine.resources import PerDeviceGpuAllocator

        lock_path = _authority_lock(self.policy_path)

        def verify():
            try:
                authorize()
            except CampaignRbacRefusal as exc:
                # The wrapper treats this as a pre-spawn refusal and removes its provisional receipt.
                raise ExternalAttemptRefusal("executor_authority_stale", str(exc)) from exc

        def guarded_factory(path):
            with interprocess_lock(lock_path, required=True):
                verify()
                allocator = (factory or PerDeviceGpuAllocator)(path)

            class GuardedAllocator:
                def __getattr__(self, name):
                    return getattr(allocator, name)

                def verify_authority(self):
                    with interprocess_lock(lock_path, required=True):
                        verify()

                def acquire(self, **request):
                    with interprocess_lock(lock_path, required=True):
                        verify()
                        return allocator.acquire(**request)

            return GuardedAllocator()

        return guarded_factory

    def _authorize_executor(self, *, action, token, declared_role_header, session_id, authority_epoch):
        # The existing wrap CLI can opt in without changing its command schema.
        if session_id is None and authority_epoch is None:
            session_id = os.environ.get("LOOPLAB_EXECUTOR_SESSION_ID")
            epoch = os.environ.get("LOOPLAB_EXECUTOR_AUTHORITY_EPOCH")
            authority_epoch = int(epoch) if epoch and re.fullmatch(r"[0-9]{1,18}", epoch) else None
        return authenticate_campaign_action(
            self.policy_path, action=action, token=token,
            declared_role_header=declared_role_header,
            session_id=session_id, authority_epoch=authority_epoch,
        )

    @staticmethod
    def _gpu_claim_pending(item: dict) -> bool:
        return bool(_gpu_request(item["gpus"])) and (
            item["status"] == "settlement_pending"
            or (item["status"] == "claiming" and _pid_alive(item) is not False)
        )

    def _load_policy(self) -> dict:
        try:
            data = strict_json_loads(self.policy_path.read_bytes())
        except (OSError, ValueError, RecursionError) as exc:
            raise CampaignRbacRefusal("policy_unavailable", f"campaign policy unavailable: {exc}") from exc
        if not isinstance(data, dict) or data.get("version") != 1:
            raise CampaignRbacRefusal("policy_invalid", "invalid campaign policy")
        return data

    def _read_state_locked(self) -> dict:
        try:
            raw = strict_json_loads(self.state_path.read_bytes())
        except FileNotFoundError:
            return {
                "version": 1,
                "committed_gpu_hours": 0.0,
                "quarantine_overrun_gpu_hours": 0.0,
                "items": [],
            }
        except (OSError, ValueError, RecursionError) as exc:
            raise CampaignRbacRefusal("queue_corrupt", f"cannot read campaign queue: {exc}") from exc
        if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("items"), list):
            raise CampaignRbacRefusal("queue_corrupt", "invalid campaign queue state")
        raw.setdefault("quarantine_overrun_gpu_hours", 0.0)
        for key in ("committed_gpu_hours", "quarantine_overrun_gpu_hours"):
            value = raw.get(key)
            try:
                number = float(value) if type(value) in (int, float) else None
            except OverflowError:
                number = None
            if number is None or not math.isfinite(number) or number < 0:
                raise CampaignRbacRefusal("queue_corrupt", "invalid campaign queue accounting")
        if any(not isinstance(item, dict) for item in raw["items"]):
            raise CampaignRbacRefusal("queue_corrupt", "invalid campaign queue accounting")
        return raw

    def _write_state_locked(self, state: dict) -> None:
        self.campaign_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.state_path, json.dumps(state, sort_keys=True), mode=0o600)

    @staticmethod
    def _reserved_hours(items: list[dict]) -> float:
        return sum(
            float(item["reserved_gpu_hours"])
            for item in items
            if item.get("status") in _ACTIVE_RESERVATION_STATUSES
        )

    @staticmethod
    def _settlement_pending_hours(items: list[dict]) -> float:
        return sum(
            float(item["reserved_gpu_hours"])
            for item in items
            if item.get("status") == "settlement_pending"
        )

    def _materialize_bounded_profile(
        self,
        *,
        step_id: str,
        base_profile: str,
        reserved_gpu_hours: float,
        n_gpus: int,
    ) -> str:
        """Bind `reserved_gpu_hours` to an executable wall/GPU ceiling before lease acquisition."""
        try:
            prof = _profile(base_profile)
        except ExternalAttemptRefusal as exc:
            raise CampaignRbacRefusal(exc.code, str(exc)) from exc
        if n_gpus <= 0:
            return base_profile
        max_gpu_s = float(reserved_gpu_hours) * 3600.0
        max_wall_s = max_gpu_s / float(n_gpus)
        if max_wall_s <= 0 or not math.isfinite(max_wall_s):
            raise CampaignRbacRefusal("budget_invalid", "reserved_gpu_hours yields non-positive wall ceiling")
        bounded = {
            "wall_timeout_s": min(float(prof["wall_timeout_s"]), max_wall_s),
            "max_gpu_seconds": min(float(prof["max_gpu_seconds"]), max_gpu_s),
            "max_attempts": 1,
        }
        self.profiles_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        prof_path = self.profiles_dir / f"{_digest(step_id)[:24]}.json"
        atomic_write_text(prof_path, json.dumps(bounded, sort_keys=True), mode=0o600)
        return str(prof_path)

    def _settle_or_pend_locked(
        self,
        state: dict,
        *,
        step_id: str,
        claim_token: str | None,
        receipt: dict,
        want_gpu: bool,
    ) -> tuple[str, float | None]:
        """Settle a claimed/pending item once when receipt + lease release are final, else pend."""
        for item in state["items"]:
            if item["step_id"] != step_id:
                continue
            if item.get("settled") is True:
                return str(item.get("status")), float(item.get("actual_gpu_hours") or 0.0)
            if claim_token is not None and item.get("claim_token") != claim_token:
                raise CampaignRbacRefusal(
                    "claim_token_mismatch",
                    f"cannot settle step {step_id!r}: active claim_token moved",
                )
            if not _is_receipt_settled(receipt, want_gpu=want_gpu):
                item["status"] = "settlement_pending"
                item["attempt_status"] = receipt.get("status")
                item["lease_released"] = receipt.get("lease_released")
                return "settlement_pending", None

            reserved_h = float(item["reserved_gpu_hours"])
            if want_gpu:
                measured = float(receipt["gpu_hours"])
                charged = max(0.0, measured)
                overrun = max(0.0, charged - reserved_h)
            else:
                charged = 0.0
                overrun = 0.0
            item["status"] = "completed" if receipt.get("exit_code") == 0 else "failed"
            item["settled"] = True
            item["actual_gpu_hours"] = charged
            item["quarantine_overrun_gpu_hours"] = overrun
            item["attempt_status"] = receipt.get("status")
            item["lease_released"] = receipt.get("lease_released", True if not want_gpu else None)
            item["finished_at"] = time.time()
            state["committed_gpu_hours"] = float(state["committed_gpu_hours"]) + charged
            state["quarantine_overrun_gpu_hours"] = (
                float(state.get("quarantine_overrun_gpu_hours", 0.0)) + overrun
            )
            return item["status"], charged
        raise CampaignRbacRefusal("step_not_found", f"unknown campaign step {step_id!r}")

    def reconcile_settlements(
        self,
        *,
        token: str,
        run_root: Path | str | None = None,
        declared_role_header: str | None = None,
        include_dead_claiming: bool = True,
        session_id: str | None = None,
        authority_epoch: int | None = None,
    ) -> list[dict]:
        """Reconcile `settlement_pending` (and optionally orphaned `claiming`) items from receipts."""
        self._authorize_executor(
            action="dispatch_prepared_step", token=token, declared_role_header=declared_role_header,
            session_id=session_id, authority_epoch=authority_epoch,
        )
        target_root = Path(run_root) if run_root is not None else (self.campaign_dir / "runs")
        reconciled: list[dict] = []
        self.campaign_dir.mkdir(parents=True, exist_ok=True)
        allowed_statuses = ("settlement_pending", "claiming") if include_dead_claiming else ("settlement_pending",)
        with interprocess_lock(self.lock_path, required=True):
            state = self._read_state_locked()
            changed = False
            for item in state["items"]:
                if item.get("settled") is True:
                    continue
                if item.get("status") not in allowed_statuses:
                    continue
                if item.get("status") == "claiming" and _pid_alive(item) is not False:
                    continue
                try:
                    attempts_dir, afd, akind = _open_contained_attempts_dir(target_root, item["name"])
                    try:
                        rpath = attempts_dir / f"{_digest(item['idempotency_key'])[:32]}.json"
                        receipt = _read_attempt_receipt(rpath, dir_fd=afd, dir_kind=akind)
                    finally:
                        if afd is not None:
                            os.close(afd)
                except ExternalAttemptRefusal:
                    receipt = {}
                if not receipt:
                    continue
                want_gpu = _requested_gpu_count(str(item.get("gpus", "auto:0"))) > 0 if item.get("gpus") != "all" else True
                new_status, charged = self._settle_or_pend_locked(
                    state,
                    step_id=item["step_id"],
                    claim_token=item.get("claim_token"),
                    receipt=receipt,
                    want_gpu=want_gpu,
                )
                changed = True
                if new_status in ("completed", "failed"):
                    reconciled.append({
                        "step_id": item["step_id"],
                        "status": new_status,
                        "charged_gpu_hours": charged,
                    })
            if changed:
                self._write_state_locked(state)
        return reconciled

    def snapshot(self, *, token: str, declared_role_header: str | None = None) -> dict:
        authenticate_campaign_action(
            self.policy_path,
            action="read_campaign",
            token=token,
            declared_role_header=declared_role_header,
        )
        self.campaign_dir.mkdir(parents=True, exist_ok=True)
        with interprocess_lock(self.lock_path, required=True):
            policy = self._load_policy()
            state = self._read_state_locked()
            reserved = self._reserved_hours(state["items"])
            pending_unknown = self._settlement_pending_hours(state["items"])
            committed = float(state["committed_gpu_hours"])
            overrun = float(state.get("quarantine_overrun_gpu_hours", 0.0))
            budget = float(policy["budget_gpu_hours"])
            return {
                "version": 1,
                "budget_gpu_hours": budget,
                "committed_gpu_hours": committed,
                "quarantine_overrun_gpu_hours": overrun,
                "reserved_gpu_hours": reserved,
                "settlement_pending_gpu_hours": pending_unknown,
                "remaining_gpu_hours": max(0.0, budget - committed - reserved),
                "items": [_public_item(it) for it in state["items"]],
            }

    def launch_gpu_direct(
        self,
        *,
        token: str,
        declared_role_header: str | None = None,
        session_id: str | None = None,
        authority_epoch: int | None = None,
        reserved_gpu_hours: float | None = None,
        step_id: str | None = None,
        credential_refs: dict[str, str] | None = None,
        executor_env: dict[str, str] | None = None,
        auto_dispatch_queue: bool = True,
        runner=wrap_command,
        **wrap_kwargs,
    ) -> dict:
        """Guard a direct GPU wrap launch by campaign RBAC, atomic budget reserve, and wall cap."""
        def authorize():
            return self._authorize_executor(
                action="launch_gpu", token=token,
                declared_role_header=declared_role_header,
                session_id=session_id, authority_epoch=authority_epoch,
            )

        auth = authorize()
        name = str(wrap_kwargs.get("name") or "")
        argv = list(wrap_kwargs.get("argv") or [])
        if not argv or any(not isinstance(a, str) or not a for a in argv):
            raise CampaignRbacRefusal("step_invalid", "direct launch requires non-empty argv")
        cleaned_refs = _validate_credential_refs(credential_refs)
        _ensure_no_raw_secrets_in_argv(argv, cleaned_refs, os.environ)

        gpus = str(wrap_kwargs.get("gpus") if wrap_kwargs.get("gpus") is not None else "auto:0")
        original_allocator_factory = allocator_factory = wrap_kwargs.get("allocator_factory")
        if "authority_epoch" in auth:
            allocator_factory = self._fence_allocator(authorize, allocator_factory)
            wrap_kwargs["allocator_factory"] = allocator_factory
        n_gpus = _requested_gpu_count(gpus, allocator_factory=allocator_factory)
        base_profile = str(wrap_kwargs.get("profile") or "default")
        try:
            prof_info = _profile(base_profile)
        except ExternalAttemptRefusal as exc:
            raise CampaignRbacRefusal(exc.code, str(exc)) from exc

        cwd_raw = wrap_kwargs.get("cwd")
        resolved_cwd = str(Path(cwd_raw).resolve()) if cwd_raw is not None else str(Path.cwd().resolve())
        telemetry_inputs = wrap_cli_telemetry_inputs(
            argv, Path(resolved_cwd), wrap_kwargs.get("harness_meta"), wrap_kwargs.get("usage_jsonl")
        )

        if n_gpus > 0:
            if reserved_gpu_hours is None:
                # Default direct reservation to profile's max_gpu_seconds * n_gpus if bounded,
                # capped only if budget permits; callers should specify reserved_gpu_hours.
                reserve_h = (float(prof_info["max_gpu_seconds"]) * float(n_gpus)) / 3600.0
            else:
                if (type(reserved_gpu_hours) not in (int, float) or isinstance(reserved_gpu_hours, bool)
                        or not math.isfinite(reserved_gpu_hours) or reserved_gpu_hours <= 0):
                    raise CampaignRbacRefusal("budget_invalid", "reserved_gpu_hours must be positive")
                reserve_h = float(reserved_gpu_hours)
        else:
            reserve_h = 0.0

        intent = {
            "launch_mode": "direct",
            "name": name,
            "argv": list(argv),
            "credential_refs": dict(sorted(cleaned_refs.items())),
            "gpus": gpus,
            "profile": base_profile,
            "cwd": resolved_cwd,
            "reserved_gpu_hours": round(reserve_h, 9),
        }
        if telemetry_inputs is not None:
            intent.update(telemetry_inputs)
        req_digest = _digest(intent)
        eff_step_id = step_id or f"direct-{name}-{req_digest[:12]}"
        if not _ID_RE.fullmatch(eff_step_id):
            raise CampaignRbacRefusal("step_invalid", f"invalid direct step_id {eff_step_id!r}")
        idem_key = str(wrap_kwargs.get("idempotency_key") or f"campaign-direct:{eff_step_id}")
        claim_token = uuid.uuid4().hex

        self.campaign_dir.mkdir(parents=True, exist_ok=True)
        with interprocess_lock(self.lock_path, required=True):
            authorize()
            policy = self._load_policy()
            state = self._read_state_locked()
            if "authority_epoch" in auth and n_gpus > 0 and any(
                self._gpu_claim_pending(item) for item in state["items"] if item["step_id"] != eff_step_id
            ):
                raise CampaignRbacRefusal("executor_busy", "campaign has another unsettled GPU claim")
            for existing in state["items"]:
                if existing["step_id"] == eff_step_id:
                    if existing.get("request_digest") != req_digest:
                        raise CampaignRbacRefusal(
                            "idempotency_conflict",
                            f"direct step_id {eff_step_id!r} already exists with a different request",
                        )
                    if existing.get("settled") is True:
                        return {**_public_item(existing), "replayed": True}
                    if existing.get("status") == "claiming" and _pid_alive(existing) is not False:
                        raise CampaignRbacRefusal("step_already_claimed", "direct step has a live claimant")
                    break
            else:
                reserved = self._reserved_hours(state["items"])
                committed = float(state["committed_gpu_hours"])
                budget = float(policy["budget_gpu_hours"])
                if n_gpus > 0 and (budget <= 0.0 or committed + reserved + reserve_h > budget + 1e-9):
                    raise CampaignRbacRefusal(
                        "budget_exceeded",
                        f"cannot launch direct GPU step ({reserve_h:.4f} GPUh): "
                        f"committed={committed:.4f}, reserved={reserved:.4f}, budget={budget:.4f}",
                    )
                item = {
                    "step_id": eff_step_id,
                    "launch_mode": "direct",
                    "name": name,
                    "argv": ["<withheld>"] if telemetry_inputs is not None else list(argv),
                    "credential_refs": cleaned_refs,
                    "gpus": gpus,
                    "profile": base_profile,
                    "cwd": resolved_cwd,
                    "reserved_gpu_hours": reserve_h,
                    "actual_gpu_hours": None,
                    "quarantine_overrun_gpu_hours": 0.0,
                    "cpu_validation_receipt": "direct_executor_launch",
                    "enqueued_by": auth["principal_id"],
                    "enqueued_at": time.time(),
                    "idempotency_key": idem_key,
                    "request_digest": req_digest,
                    "status": "claiming",
                    "settled": False,
                    "claim_token": claim_token,
                    "claimed_at": time.time(),
                    "pid": os.getpid(),
                    "pid_starttime": process_start_time(os.getpid()),
                }
                state["items"].append(item)
                self._write_state_locked(state)

            for existing in state["items"]:
                if existing["step_id"] == eff_step_id and not existing.get("settled"):
                    existing["claim_token"] = claim_token
                    existing["pid"] = os.getpid()
                    existing["pid_starttime"] = process_start_time(os.getpid())
                    self._write_state_locked(state)
                    break

        exec_argv = _resolve_executor_argv(
            argv, cleaned_refs, dict(os.environ if executor_env is None else executor_env)
        )
        gpu_cap_s = (reserve_h * 3600.0) if n_gpus > 0 else None
        if n_gpus > 0:
            self._materialize_bounded_profile(
                step_id=eff_step_id,
                base_profile=base_profile,
                reserved_gpu_hours=reserve_h,
                n_gpus=n_gpus,
            )
        target_root = Path(wrap_kwargs.get("run_root") or (self.campaign_dir / "runs"))
        user_on_release = wrap_kwargs.get("on_lease_released")
        dispatched_chain: list[dict] = []

        def _dispatch_on_release():
            if auto_dispatch_queue and n_gpus > 0:
                try:
                    nxt = self.dispatch_next_on_release(
                        token=token, session_id=session_id, authority_epoch=authority_epoch,
                        run_root=target_root, runner=runner,
                        allocator_factory=original_allocator_factory, executor_env=executor_env,
                    )
                except CampaignRbacRefusal:
                    if "authority_epoch" not in auth:
                        raise
                    try:
                        authorize()
                    except CampaignRbacRefusal:
                        # Rotation fences new work while the previous lease settles normally.
                        return
                    raise
                if nxt is not None:
                    dispatched_chain.append(nxt)

        def _release_hook():
            if user_on_release is not None:
                user_on_release()
            if "authority_epoch" not in auth:
                _dispatch_on_release()

        call_kwargs = dict(wrap_kwargs)
        if telemetry_inputs is not None and call_kwargs.get("harness_meta") is not None:
            call_kwargs["harness_meta"] = telemetry_inputs["harness_meta"]
        call_kwargs.update({
            "name": name,
            "argv": exec_argv,
            "run_root": target_root,
            "gpus": gpus,
            "profile": base_profile,
            "idempotency_key": idem_key,
            "cwd": resolved_cwd,
            **({"max_gpu_seconds_cap": gpu_cap_s} if gpu_cap_s is not None else {}),
            "on_lease_released": _release_hook if (user_on_release is not None or auto_dispatch_queue) else None,
        })
        try:
            authorize()
            receipt = runner(**call_kwargs)
        except (ExternalAttemptRefusal, CampaignRbacRefusal) as exc:
            with interprocess_lock(self.lock_path, required=True):
                state = self._read_state_locked()
                for item in state["items"]:
                    if item["step_id"] == eff_step_id and item.get("claim_token") == claim_token:
                        if isinstance(exc, CampaignRbacRefusal) or exc.code == "executor_authority_stale":
                            state["items"].remove(item)
                            break
                        if exc.code == "spawn_failed":
                            item["status"] = "settlement_pending"
                        else:
                            item["status"] = "refused"
                            item["settled"] = True
                        item["refusal_code"] = exc.code
                self._write_state_locked(state)
            raise

        with interprocess_lock(self.lock_path, required=True):
            state = self._read_state_locked()
            settled_status, charged = self._settle_or_pend_locked(
                state,
                step_id=eff_step_id,
                claim_token=claim_token,
                receipt=receipt,
                want_gpu=n_gpus > 0,
            )
            self._write_state_locked(state)
        if "authority_epoch" in auth and settled_status != "settlement_pending":
            _dispatch_on_release()
        return {
            **receipt,
            "campaign_step_id": eff_step_id,
            "campaign_status": settled_status,
            "charged_gpu_hours": charged,
            "auto_dispatched": dispatched_chain,
        }

    def enqueue_prepared_step(
        self,
        *,
        token: str,
        step_id: str,
        name: str,
        argv: list[str],
        gpus: str,
        reserved_gpu_hours: float,
        cwd: Path | str | None = None,
        profile: str = "default",
        cpu_validation_receipt: str,
        credential_refs: dict[str, str] | None = None,
        declared_role_header: str | None = None,
        stage: str = "fit",
        launch_inputs: dict | None = None,
    ) -> dict:
        """Atomically reserve phase GPU-hour budget and enqueue a CPU-validated next step."""
        auth = authenticate_campaign_action(
            self.policy_path,
            action="enqueue_prepared_step",
            token=token,
            declared_role_header=declared_role_header,
        )
        if not isinstance(step_id, str) or not _ID_RE.fullmatch(step_id):
            raise CampaignRbacRefusal("step_invalid", "step_id must be a safe 1-128 char identifier")
        if not isinstance(name, str) or not _ID_RE.fullmatch(name):
            raise CampaignRbacRefusal("step_invalid", "name must be a safe identifier")
        if not isinstance(cpu_validation_receipt, str) or not cpu_validation_receipt.strip():
            raise CampaignRbacRefusal("cpu_validation_missing",
                                      "queued GPU step requires a non-empty cpu_validation_receipt")
        if (type(reserved_gpu_hours) not in (int, float) or isinstance(reserved_gpu_hours, bool)
                or not math.isfinite(reserved_gpu_hours) or reserved_gpu_hours <= 0):
            raise CampaignRbacRefusal("budget_invalid", "reserved_gpu_hours must be positive")
        if not argv or any(not isinstance(a, str) or not a for a in argv):
            raise CampaignRbacRefusal("step_invalid", "prepared step requires non-empty argv")
        if not isinstance(stage, str) or not stage.strip():
            raise CampaignRbacRefusal("step_invalid", "stage must be a non-empty string")
        if launch_inputs is not None and not isinstance(launch_inputs, dict):
            raise CampaignRbacRefusal("step_invalid", "launch_inputs must be an object")

        cleaned_refs = _validate_credential_refs(credential_refs)
        _ensure_no_raw_secrets_in_argv(list(argv), cleaned_refs, os.environ)
        try:
            _profile(profile)
        except ExternalAttemptRefusal as exc:
            raise CampaignRbacRefusal(exc.code, str(exc)) from exc
        if str(gpus).strip().lower() != "all":
            _requested_gpu_count(str(gpus))

        resolved_cwd = str(Path(cwd).resolve()) if cwd is not None else str(Path.cwd().resolve())
        intent = {
            "launch_mode": "queued",
            "name": name,
            "argv": list(argv),
            "credential_refs": dict(sorted(cleaned_refs.items())),
            "gpus": str(gpus),
            "profile": str(profile),
            "cwd": resolved_cwd,
            "reserved_gpu_hours": round(float(reserved_gpu_hours), 9),
            "cpu_validation_receipt": cpu_validation_receipt.strip(),
        }
        if stage != "fit":
            intent["stage"] = stage.strip()
        if launch_inputs:
            intent["launch_inputs"] = dict(launch_inputs)
        req_digest = _digest(intent)

        self.campaign_dir.mkdir(parents=True, exist_ok=True)
        with interprocess_lock(self.lock_path, required=True):
            policy = self._load_policy()
            state = self._read_state_locked()
            for existing in state["items"]:
                if existing["step_id"] == step_id:
                    if existing.get("request_digest") != req_digest:
                        raise CampaignRbacRefusal(
                            "idempotency_conflict",
                            f"step_id {step_id!r} already bound to a different prepared step request",
                        )
                    return {**_public_item(existing), "replayed": True}
            reserved = self._reserved_hours(state["items"])
            committed = float(state["committed_gpu_hours"])
            budget = float(policy["budget_gpu_hours"])
            if committed + reserved + float(reserved_gpu_hours) > budget + 1e-9:
                raise CampaignRbacRefusal(
                    "budget_exceeded",
                    f"cannot reserve {reserved_gpu_hours:.4f} GPUh: "
                    f"committed={committed:.4f}, reserved={reserved:.4f}, budget={budget:.4f}",
                )
            item = {
                "step_id": step_id,
                "launch_mode": "queued",
                "name": name,
                "argv": list(argv),
                "credential_refs": cleaned_refs,
                "gpus": str(gpus),
                "profile": str(profile),
                "cwd": resolved_cwd,
                "reserved_gpu_hours": float(reserved_gpu_hours),
                "actual_gpu_hours": None,
                "quarantine_overrun_gpu_hours": 0.0,
                "cpu_validation_receipt": cpu_validation_receipt.strip(),
                "enqueued_by": auth["principal_id"],
                "enqueued_at": time.time(),
                "idempotency_key": f"campaign-step:{step_id}",
                "request_digest": req_digest,
                "status": "queued",
                "settled": False,
                "claim_token": None,
                "pid": None,
                "pid_starttime": None,
            }
            if stage != "fit":
                item["stage"] = stage.strip()
            if launch_inputs:
                item["launch_inputs"] = dict(launch_inputs)
            state["items"].append(item)
            self._write_state_locked(state)
            return {**_public_item(item), "replayed": False}

    def dispatch_next_on_release(
        self,
        *,
        token: str,
        run_root: Path | str | None = None,
        runner=wrap_command,
        declared_role_header: str | None = None,
        session_id: str | None = None,
        authority_epoch: int | None = None,
        executor_env: dict[str, str] | None = None,
        **runner_kwargs,
    ) -> dict | None:
        """Claim and execute at most one prepared step upon GPU release; crash- and race-safe."""
        def authorize():
            return self._authorize_executor(
                action="dispatch_prepared_step", token=token,
                declared_role_header=declared_role_header,
                session_id=session_id, authority_epoch=authority_epoch,
            )

        auth = authorize()
        target_root = Path(run_root) if run_root is not None else (self.campaign_dir / "runs")
        self.reconcile_settlements(
            token=token,
            run_root=target_root,
            declared_role_header=declared_role_header,
            include_dead_claiming=False,
            session_id=session_id, authority_epoch=authority_epoch,
        )

        self.campaign_dir.mkdir(parents=True, exist_ok=True)
        chosen = None
        claim_token = uuid.uuid4().hex
        with interprocess_lock(self.lock_path, required=True):
            authorize()
            state = self._read_state_locked()
            if "authority_epoch" in auth and any(map(self._gpu_claim_pending, state["items"])):
                return None
            for item in state["items"]:
                if item.get("status") == "settlement_pending":
                    # An unsettled attempt still holds an ambiguous GPU outcome; do not launch a
                    # new queued head item behind an unreconciled head reservation.
                    return None
                if item["status"] == "claiming":
                    alive = _pid_alive(item)
                    if alive is not False:
                        return None
                    item["claim_token"] = claim_token
                    item["pid"] = os.getpid()
                    item["pid_starttime"] = process_start_time(os.getpid())
                    chosen = dict(item)
                    break
                if item["status"] == "queued":
                    item["status"] = "claiming"
                    item["claim_token"] = claim_token
                    item["claimed_at"] = time.time()
                    item["pid"] = os.getpid()
                    item["pid_starttime"] = process_start_time(os.getpid())
                    chosen = dict(item)
                    break
            if chosen is not None:
                self._write_state_locked(state)

        if chosen is None:
            return None

        allocator_factory = runner_kwargs.get("allocator_factory")
        if "authority_epoch" in auth:
            allocator_factory = self._fence_allocator(authorize, allocator_factory)
            runner_kwargs["allocator_factory"] = allocator_factory
        n_gpus = _requested_gpu_count(str(chosen["gpus"]), allocator_factory=allocator_factory)
        gpu_cap_s = (float(chosen["reserved_gpu_hours"]) * 3600.0) if n_gpus > 0 else None
        if n_gpus > 0:
            self._materialize_bounded_profile(
                step_id=chosen["step_id"],
                base_profile=str(chosen["profile"]),
                reserved_gpu_hours=float(chosen["reserved_gpu_hours"]),
                n_gpus=n_gpus,
            )
        exec_argv = _resolve_executor_argv(
            list(chosen["argv"]),
            chosen.get("credential_refs"),
            dict(os.environ if executor_env is None else executor_env),
        )

        merged_runner_kwargs = dict(runner_kwargs)
        for stored_key, stored_val in (chosen.get("launch_inputs") or {}).items():
            merged_runner_kwargs[stored_key] = stored_val
        if "stage" in chosen:
            merged_runner_kwargs["stage"] = chosen["stage"]

        try:
            authorize()
            receipt = runner(
                name=chosen["name"],
                argv=exec_argv,
                run_root=target_root,
                gpus=chosen["gpus"],
                profile=str(chosen["profile"]),
                idempotency_key=chosen["idempotency_key"],
                cwd=chosen["cwd"],
                **({"max_gpu_seconds_cap": gpu_cap_s} if gpu_cap_s is not None else {}),
                **merged_runner_kwargs,
            )
        except (ExternalAttemptRefusal, CampaignRbacRefusal) as exc:
            with interprocess_lock(self.lock_path, required=True):
                state = self._read_state_locked()
                for item in state["items"]:
                    if item["step_id"] == chosen["step_id"] and item.get("claim_token") == claim_token:
                        if isinstance(exc, CampaignRbacRefusal) or exc.code == "executor_authority_stale":
                            item["status"] = "queued"
                            item["claim_token"] = None
                        elif exc.code == "spawn_failed":
                            item["status"] = "settlement_pending"
                        else:
                            item["status"] = "refused"
                            item["settled"] = True
                        item["refusal_code"] = exc.code
                self._write_state_locked(state)
            raise

        with interprocess_lock(self.lock_path, required=True):
            state = self._read_state_locked()
            settled_status, charged = self._settle_or_pend_locked(
                state,
                step_id=chosen["step_id"],
                claim_token=claim_token,
                receipt=receipt,
                want_gpu=n_gpus > 0,
            )
            self._write_state_locked(state)
        return {
            "step_id": chosen["step_id"],
            "status": settled_status,
            "receipt": receipt,
            "charged_gpu_hours": charged,
        }


__all__ = [
    "CAMPAIGN_ROLES",
    "CampaignNextStepQueue",
    "CampaignRbacRefusal",
    "ROLE_PERMISSIONS",
    "authenticate_campaign_action",
    "create_campaign_policy",
    "hash_role_token",
]
