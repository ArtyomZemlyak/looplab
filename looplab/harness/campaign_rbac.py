"""Campaign-level Role-Based Access Control (RBAC) and atomic Next-Step Queue.

Separates credentials and capabilities across three campaign principals:
- ``director``: manages campaign GPU-hour budget, approves/enqueues CPU-prepared next steps,
  reads telemetry and audits; does not execute GPU attempts directly when sole-executor discipline
  is active.
- ``sole_gpu_executor``: owns GPU attempt execution, claims and dispatches prepared queue items
  upon device release, and records attempt-bound GPU telemetry.
- ``cpu_auditor``: reads progress/metrics, authors CPU reviews and validates candidate specs, but
  is strictly denied GPU launch and queue dispatch authority.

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

from looplab.core.atomicio import atomic_write_text
from looplab.core.errors import ConfigRefusal
from looplab.events.eventstore import interprocess_lock
from looplab.harness.external_attempts import (
    ExternalAttemptRefusal,
    _pid_alive,
    process_start_time,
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


class CampaignRbacRefusal(ConfigRefusal):
    """Deliberate refusal when campaign role credentials or queue budget invariants fail."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def hash_role_token(token: str) -> str:
    if not isinstance(token, str) or len(token.strip()) < 8:
        raise CampaignRbacRefusal("credential_invalid", "role token must be at least 8 characters")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_campaign_policy(
    path: Path,
    *,
    role_tokens: dict[str, str],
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
    policy = {
        "version": 1,
        "budget_gpu_hours": float(budget_gpu_hours),
        "principals": principals,
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(policy, sort_keys=True), mode=0o600)
    return policy


def authenticate_campaign_action(
    policy_or_path: dict | Path,
    *,
    action: str,
    token: str | None = None,
    declared_role_header: str | None = None,
) -> dict:
    """Authenticate caller token against campaign policy and verify permission for ``action``.

    ``declared_role_header`` alone is NEVER accepted without a valid matching token, and a header
    claiming higher privileges than the token's bound role is rejected fail-closed.
    """
    if isinstance(policy_or_path, dict):
        policy = policy_or_path
    else:
        try:
            policy = json.loads(Path(policy_or_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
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
        expected_sha = entry.get("token_sha256", "")
        if isinstance(expected_sha, str) and hmac.compare_digest(supplied_sha, expected_sha):
            matched_id = pid
            matched_role = entry.get("role")
            break
    if matched_role not in CAMPAIGN_ROLES:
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
    return {"principal_id": matched_id, "role": matched_role, "action": action}


class CampaignNextStepQueue:
    """Durable, budget-reserving CPU-prepared queue with single-dispatch semantics on GPU release."""

    def __init__(self, campaign_dir: Path, *, policy_path: Path | None = None):
        self.campaign_dir = Path(campaign_dir)
        self.policy_path = Path(policy_path) if policy_path is not None else (self.campaign_dir / "campaign_policy.json")
        self.state_path = self.campaign_dir / "next_step_queue.json"
        self.lock_path = self.campaign_dir / "next_step_queue.lock"

    def _load_policy(self) -> dict:
        try:
            data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CampaignRbacRefusal("policy_unavailable", f"campaign policy unavailable: {exc}") from exc
        if not isinstance(data, dict) or data.get("version") != 1:
            raise CampaignRbacRefusal("policy_invalid", "invalid campaign policy")
        return data

    def _read_state_locked(self) -> dict:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "committed_gpu_hours": 0.0, "items": []}
        except (OSError, ValueError) as exc:
            raise CampaignRbacRefusal("queue_corrupt", f"cannot read campaign queue: {exc}") from exc
        if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("items"), list):
            raise CampaignRbacRefusal("queue_corrupt", "invalid campaign queue state")
        return raw

    def _write_state_locked(self, state: dict) -> None:
        self.campaign_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.state_path, json.dumps(state, sort_keys=True), mode=0o600)

    @staticmethod
    def _reserved_hours(items: list[dict]) -> float:
        return sum(
            float(item["reserved_gpu_hours"])
            for item in items
            if item.get("status") in ("queued", "claiming")
        )

    def snapshot(self, *, token: str) -> dict:
        authenticate_campaign_action(self.policy_path, action="read_campaign", token=token)
        self.campaign_dir.mkdir(parents=True, exist_ok=True)
        with interprocess_lock(self.lock_path, required=True):
            policy = self._load_policy()
            state = self._read_state_locked()
            reserved = self._reserved_hours(state["items"])
            committed = float(state["committed_gpu_hours"])
            return {
                "version": 1,
                "budget_gpu_hours": float(policy["budget_gpu_hours"]),
                "committed_gpu_hours": committed,
                "reserved_gpu_hours": reserved,
                "remaining_gpu_hours": max(0.0, float(policy["budget_gpu_hours"]) - committed - reserved),
                "items": list(state["items"]),
            }

    def launch_gpu_direct(self, *, token: str, declared_role_header: str | None = None,
                          runner=wrap_command, **wrap_kwargs) -> dict:
        """Guard a direct GPU wrap launch by campaign RBAC and budget before any lease is taken."""
        authenticate_campaign_action(
            self.policy_path,
            action="launch_gpu",
            token=token,
            declared_role_header=declared_role_header,
        )
        return runner(**wrap_kwargs)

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
        declared_role_header: str | None = None,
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
        if not isinstance(cpu_validation_receipt, str) or not cpu_validation_receipt.strip():
            raise CampaignRbacRefusal("cpu_validation_missing",
                                      "queued GPU step requires a non-empty cpu_validation_receipt")
        if (type(reserved_gpu_hours) not in (int, float) or isinstance(reserved_gpu_hours, bool)
                or not math.isfinite(reserved_gpu_hours) or reserved_gpu_hours <= 0):
            raise CampaignRbacRefusal("budget_invalid", "reserved_gpu_hours must be positive")
        if not argv or any(not isinstance(a, str) or not a for a in argv):
            raise CampaignRbacRefusal("step_invalid", "prepared step requires non-empty argv")

        self.campaign_dir.mkdir(parents=True, exist_ok=True)
        with interprocess_lock(self.lock_path, required=True):
            policy = self._load_policy()
            state = self._read_state_locked()
            for existing in state["items"]:
                if existing["step_id"] == step_id:
                    return {**existing, "replayed": True}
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
                "name": name,
                "argv": list(argv),
                "gpus": gpus,
                "profile": profile,
                "cwd": str(Path(cwd).resolve()) if cwd is not None else str(Path.cwd()),
                "reserved_gpu_hours": float(reserved_gpu_hours),
                "actual_gpu_hours": None,
                "cpu_validation_receipt": cpu_validation_receipt.strip(),
                "enqueued_by": auth["principal_id"],
                "enqueued_at": time.time(),
                "idempotency_key": f"campaign-step:{step_id}",
                "status": "queued",
                "claim_token": None,
                "pid": None,
                "pid_starttime": None,
            }
            state["items"].append(item)
            self._write_state_locked(state)
            return {**item, "replayed": False}

    def dispatch_next_on_release(
        self,
        *,
        token: str,
        run_root: Path | str | None = None,
        runner=wrap_command,
        declared_role_header: str | None = None,
        **runner_kwargs,
    ) -> dict | None:
        """Claim and execute at most one prepared step upon GPU release; crash- and race-safe."""
        authenticate_campaign_action(
            self.policy_path,
            action="dispatch_prepared_step",
            token=token,
            declared_role_header=declared_role_header,
        )
        self.campaign_dir.mkdir(parents=True, exist_ok=True)
        chosen = None
        claim_token = uuid.uuid4().hex
        with interprocess_lock(self.lock_path, required=True):
            state = self._read_state_locked()
            for item in state["items"]:
                if item["status"] == "claiming":
                    alive = _pid_alive(item)
                    # If another live process is currently dispatching this head item, do not double-dispatch!
                    if alive is not False:
                        return None
                    # Previous dispatcher died mid-claim: recover using the exact same idempotency_key.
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

        target_root = Path(run_root) if run_root is not None else (self.campaign_dir / "runs")
        try:
            receipt = runner(
                name=chosen["name"],
                argv=chosen["argv"],
                run_root=target_root,
                gpus=chosen["gpus"],
                profile=chosen["profile"],
                idempotency_key=chosen["idempotency_key"],
                cwd=chosen["cwd"],
                **runner_kwargs,
            )
        except ExternalAttemptRefusal as exc:
            with interprocess_lock(self.lock_path, required=True):
                state = self._read_state_locked()
                for item in state["items"]:
                    if item["step_id"] == chosen["step_id"] and item.get("claim_token") == claim_token:
                        item["status"] = "refused"
                        item["refusal_code"] = exc.code
                self._write_state_locked(state)
            raise

        measured = receipt.get("gpu_hours")
        charged = (
            min(float(chosen["reserved_gpu_hours"]), max(0.0, float(measured)))
            if type(measured) in (int, float) and not isinstance(measured, bool) and math.isfinite(measured)
            else float(chosen["reserved_gpu_hours"])
        )
        # Never under-bill actual measured GPU usage if it exceeded the estimate, while preserving budget accounting.
        if type(measured) in (int, float) and not isinstance(measured, bool) and math.isfinite(measured):
            charged = max(0.0, float(measured))

        with interprocess_lock(self.lock_path, required=True):
            state = self._read_state_locked()
            for item in state["items"]:
                if item["step_id"] == chosen["step_id"]:
                    item["status"] = "completed" if receipt.get("exit_code") == 0 else "failed"
                    item["actual_gpu_hours"] = charged
                    item["finished_at"] = time.time()
                    item["attempt_status"] = receipt.get("status")
            state["committed_gpu_hours"] = float(state["committed_gpu_hours"]) + charged
            self._write_state_locked(state)
        return {"step_id": chosen["step_id"], "receipt": receipt, "charged_gpu_hours": charged}


__all__ = [
    "CAMPAIGN_ROLES",
    "CampaignNextStepQueue",
    "CampaignRbacRefusal",
    "ROLE_PERMISSIONS",
    "authenticate_campaign_action",
    "create_campaign_policy",
    "hash_role_token",
]
