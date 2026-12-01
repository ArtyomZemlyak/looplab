"""Zero-rewrite external command attempts with durable idempotency receipts.

A receipt is the authority for one invocation, not a native LoopLab run or an evaluator-verified
result. Claims are serialized across processes; retries return the original outcome and never
spawn twice. The child inherits no secret-named environment, while persisted output is screened
independently by the standard redactor.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path

from looplab.core.admission_registry import check_pre_lease_admission
from looplab.core.artifact_manifest import verify_file
from looplab.core.attempt_identity import redact_argv, resolved_launch
from looplab.core.atomicio import atomic_write_text
from looplab.core.envsafe import is_secret_env
from looplab.core.errors import ConfigRefusal
from looplab.core.redact import redact_output_tail
from looplab.core.runtime_build import attempt_runtime_builds
from looplab.events.eventstore import interprocess_lock

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_TERMINAL = {"succeeded", "failed", "outcome_unknown"}
_RETRY_UNKNOWN_AFTER_S = 30.0
_RETRY_WAIT_CAP_S = 86400.0


class ExternalAttemptRefusal(ConfigRefusal):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def _profile(value) -> dict:
    if value in ("default", "agent-minimal", "cpu", "gpu-smoke"):
        timeout = {"default": 86400.0, "agent-minimal": 86400.0,
                   "cpu": 3600.0, "gpu-smoke": 300.0}[value]
        return {"name": value, "wall_timeout_s": timeout,
                "max_gpu_seconds": timeout, "max_attempts": 1}
    path = Path(value)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExternalAttemptRefusal("profile_unavailable", f"invalid wrap profile {value!r}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ExternalAttemptRefusal("profile_invalid", "a wrap profile must be a JSON object")
    out = {"name": str(path.resolve()), "wall_timeout_s": raw.get("wall_timeout_s"),
           "max_gpu_seconds": raw.get("max_gpu_seconds"), "max_attempts": raw.get("max_attempts", 1)}
    for key in ("wall_timeout_s", "max_gpu_seconds"):
        number = out[key]
        if type(number) not in (int, float) or isinstance(number, bool) \
                or not math.isfinite(number) or number <= 0:
            raise ExternalAttemptRefusal("budget_refused", f"wrap profile needs positive {key}")
        out[key] = float(number)
    if type(out["max_attempts"]) is not int or out["max_attempts"] != 1:
        raise ExternalAttemptRefusal("budget_refused", "wrap currently permits exactly one attempt per key")
    out["wall_timeout_s"] = min(out["wall_timeout_s"], 86400.0)
    return out


def _receipt_path(run_root: Path, name: str, key: str) -> Path:
    return run_root / name / "attempts" / f"{_digest(key)[:32]}.json"


def _read(path: Path) -> dict:
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ExternalAttemptRefusal("receipt_unreadable", f"cannot read external receipt {path}: {exc}") from exc
    if not isinstance(row, dict) or not isinstance(row.get("request_digest"), str):
        raise ExternalAttemptRefusal("receipt_invalid", f"invalid external receipt {path}")
    return row


def _write(path: Path, row: dict) -> None:
    atomic_write_text(path, json.dumps(row, sort_keys=True, ensure_ascii=False), mode=0o600)


def _mark_unknown(path: Path, row: dict, reason: str, *, only_if_same=False) -> dict:
    with interprocess_lock(Path(str(path) + ".lock"), required=True):
        current = _read(path)
        if current.get("status") in _TERMINAL or (only_if_same and any(
                current.get(key) != row.get(key) for key in ("status", "pid", "pid_starttime"))):
            return current
        current.update({"status": "outcome_unknown", "exit_code": None,
                        "unknown_reason": reason[:500], "finished_at": time.time()})
        _write(path, current)
        return current


def _pid_alive(row: dict) -> bool | None:
    """False only when this exact PID/starttime is gone; None means unsupported/unreadable."""
    if not sys.platform.startswith("linux"):
        return None
    pid, start = row.get("pid"), row.get("pid_starttime")
    if type(pid) is not int or type(start) is not int:
        return None
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        fields = raw[raw.rindex(b")") + 2:].split()
        if int(fields[19]) != start:
            return False
        return fields[0] != b"Z"
    except (ValueError, IndexError):
        return None


def _replay(path: Path, digest: str, *, sleep=time.sleep, clock=time.monotonic) -> dict:
    started = clock()
    while True:
        row = _read(path)
        if row.get("request_digest") != digest:
            raise ExternalAttemptRefusal(
                "idempotency_conflict", "this idempotency key already names a different invocation")
        if row.get("status") in _TERMINAL:
            return {**row, "replayed": True, "spawned": False}
        alive = _pid_alive(row)
        age = time.time() - float(row.get("claimed_at", time.time()))
        # A child reaps just BEFORE its parent writes the terminal receipt. Do not turn that tiny
        # settlement race into outcome_unknown; only a persistently unreconciled process is unknown.
        if alive is False and age >= _RETRY_UNKNOWN_AFTER_S:
            return {**_mark_unknown(path, row, "the recorded process exited without a terminal receipt",
                                     only_if_same=True),
                    "replayed": True, "spawned": False}
        if row.get("status") == "claimed" and alive is False and age >= _RETRY_UNKNOWN_AFTER_S:
            return {**_mark_unknown(path, row, "the claimant exited before recording a spawn",
                                     only_if_same=True),
                    "replayed": True, "spawned": False}
        if clock() - started >= _RETRY_WAIT_CAP_S:
            return {**row, "replayed": True, "spawned": False,
                    "unknown_reason": "the retry wait expired without a terminal receipt"}
        sleep(0.05)


def _gpu_request(spec: str, allocator=None) -> dict | None:
    text = str(spec if spec is not None else "auto:0").strip()
    if not text or text.lower() == "auto:0":
        return None
    if text.lower().startswith("auto:"):
        try:
            count = int(text.split(":", 1)[1])
        except ValueError as exc:
            raise ExternalAttemptRefusal("gpu_spec_invalid", f"invalid --gpus {spec!r}") from exc
        if count < 0:
            raise ExternalAttemptRefusal("gpu_spec_invalid", f"invalid --gpus {spec!r}")
        return None if count == 0 else {"count": count}
    if text.lower() == "all":
        if allocator is None:
            return {"all": True}
        count = len(allocator.inventory)
        if count <= 0:
            raise ExternalAttemptRefusal("gpu_unavailable", "no physical GPUs are visible")
        return {"count": count}
    parts = [part.strip() for part in text.split(",")]
    if not parts or any(not part for part in parts):
        raise ExternalAttemptRefusal("gpu_spec_invalid", f"invalid --gpus {spec!r}")
    return {"devices": parts}


def _environment(lease) -> dict:
    if lease is None:
        return {"CUDA_VISIBLE_DEVICES": ""}
    return {"CUDA_VISIBLE_DEVICES": lease.cuda_visible_devices}


def run_argv(*args, **kwargs):
    """Late-bound runtime seam (kept patchable for admission-refusal tests)."""
    from looplab.runtime.sandbox import run_argv as implementation
    return implementation(*args, **kwargs)


def process_start_time(pid: int):
    from looplab.runtime.sandbox import process_start_time as implementation
    return implementation(pid)


def wrap_command(*, name: str, argv: list[str], run_root="runs", gpus: str = "auto:0",
                 profile: str = "default", idempotency_key: str = "", cwd=None,
                 allocator_factory=None, sleep=time.sleep, clock=time.monotonic,
                 config_files=None, data_slice=None, admission_registry=None,
                 stage: str = "fit", hypothesis: dict | None = None,
                 admission_audit_log=None, gpu_sampler=None,
                 on_lease_released=None) -> dict:
    """Execute argv exactly once under an external attempt receipt and return that receipt."""
    # Deferred by layering: harness composes the engine allocator and runtime sandbox only at call.
    from looplab.engine.resources import PerDeviceGpuAllocator, default_gpu_host_lease_path
    from looplab.runtime.sandbox import GpuPinUnenforceable, process_ownership_alive

    if allocator_factory is None:
        allocator_factory = PerDeviceGpuAllocator
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or ".." in name:
        raise ExternalAttemptRefusal("name_invalid", "--name must be a safe 1-64 character slug")
    if not argv or not argv[0] or any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
        raise ExternalAttemptRefusal("argv_invalid", "wrap needs a non-empty argv after --")
    working = Path(cwd) if cwd is not None else Path.cwd()
    try:
        working = working.resolve(strict=True)
    except OSError as exc:
        raise ExternalAttemptRefusal("cwd_unavailable", f"cannot resolve wrap cwd {working}: {exc}") from exc
    if not working.is_dir():
        raise ExternalAttemptRefusal("cwd_unavailable", f"wrap cwd is not a directory: {working}")
    prof = _profile(profile)
    config_files = config_files or []
    data_slice = data_slice or {}
    if not isinstance(config_files, list) or not isinstance(data_slice, dict):
        raise ExternalAttemptRefusal("launch_inputs_invalid",
                                     "config_files must be a list and data_slice an object")
    for cfg_row in config_files:
        if not isinstance(cfg_row, dict):
            raise ExternalAttemptRefusal("launch_inputs_invalid", "config_files entries must be objects")
        try:
            verify_file(working, cfg_row)
        except (OSError, ValueError) as exc:
            raise ExternalAttemptRefusal(
                "config_file_invalid",
                redact_output_tail(f"invalid config file: {exc}", entropy=True, env=os.environ),
            ) from exc
    gpu_spec = str(gpus if gpus is not None else "auto:0")
    want_gpu = _gpu_request(gpu_spec) is not None
    if want_gpu and prof["max_gpu_seconds"] < prof["wall_timeout_s"]:
        raise ExternalAttemptRefusal(
            "budget_refused", "GPU wall timeout exceeds the profile's max_gpu_seconds")
    admission_receipt = None
    if admission_registry is not None:
        h_spec = hypothesis if isinstance(hypothesis, dict) else {}
        admission_receipt = check_pre_lease_admission(
            admission_registry,
            stage=stage,
            factors=h_spec.get("factors"),
            new_factors=h_spec.get("new_factors"),
            operator_override=h_spec.get("operator_override"),
            technical_retry=bool(h_spec.get("technical_retry", False)),
            audit_log=admission_audit_log,
        )
    key = idempotency_key or _digest({"name": name, "argv": argv, "cwd": str(working),
                                      "gpus": gpus, "profile": prof})
    if len(key) > 200 or "\x00" in key:
        raise ExternalAttemptRefusal("key_invalid", "idempotency key is empty or too long")
    request = {"name": name, "argv": list(argv), "cwd": str(working),
               "gpus": gpu_spec, "profile": prof}
    digest = _digest({**request, "config_files": config_files, "data_slice": data_slice}
                     if config_files or data_slice else request)
    public_request = {**request, "argv": redact_argv(argv, os.environ),
                      "cwd": redact_output_tail(str(working), entropy=True, env=os.environ),
                      "profile": {**prof, "name": redact_output_tail(
                          prof["name"], entropy=True, env=os.environ)}}
    path = _receipt_path(Path(run_root).resolve(), name, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    with interprocess_lock(Path(str(path) + ".lock"), required=True):
        existing = _read(path)
        if existing:
            replay = True
        else:
            replay = False
            row = {"version": 1, "trust": "external_observed", "status": "claimed",
                   "request_digest": digest, **public_request,
                   **({"admission": admission_receipt} if admission_receipt is not None else {}),
                   "claimed_at": time.time(), "runtime_builds": attempt_runtime_builds(),
                   "pid": os.getpid(), "pid_starttime": process_start_time(os.getpid())}
            _write(path, row)
    if replay:
        return _replay(path, digest, sleep=sleep, clock=clock)

    lease = None
    lease_allocator = None
    ownership = {}
    spawn_started = False
    queue_started_at = clock()
    lease_acquired_at = None
    collector = None
    try:
        if want_gpu:
            lease_allocator = allocator_factory(default_gpu_host_lease_path())
            request_gpu = _gpu_request(gpu_spec, lease_allocator)
            deadline = clock() + prof["wall_timeout_s"]
            while lease is None:
                try:
                    lease = lease_allocator.acquire(**request_gpu)
                except GpuPinUnenforceable as exc:
                    raise ExternalAttemptRefusal(
                        "gpu_unavailable" if "visible" in str(exc) else "gpu_spec_invalid",
                        str(exc)) from exc
                if lease is None:
                    if clock() >= deadline:
                        raise ExternalAttemptRefusal(
                            "gpu_unavailable", "GPU lease did not become available within the budget")
                    sleep(0.05)
            lease_acquired_at = clock()
            if gpu_sampler is not None and lease.physical_ids:
                from looplab.harness.gpu_telemetry import AttemptGpuTelemetryCollector
                collector = AttemptGpuTelemetryCollector(
                    attempt_id=f"{name}:{path.stem}",
                    phase=stage,
                    devices=list(lease.physical_ids),
                )
                collector.poll_once(gpu_sampler, timestamp=lease_acquired_at)

        def spawned(proc):
            start = process_start_time(proc.pid)
            with interprocess_lock(Path(str(path) + ".lock"), required=True):
                row = _read(path)
                row.update({"status": "running", "child_pid": proc.pid,
                            "pid": proc.pid, "pid_starttime": start, "spawned_at": time.time()})
                _write(path, row)

        env = _environment(lease)
        launch = resolved_launch(argv=argv, cwd=working, env={**os.environ, **env},
                                 config_files=config_files, data_slice=data_slice)
        with interprocess_lock(Path(str(path) + ".lock"), required=True):
            row = _read(path)
            row["resolved_launch"] = launch
            _write(path, row)
        spawn_started = True
        rc, out, err, timed_out = run_argv(argv, str(working), prof["wall_timeout_s"], env,
                                           max_output_bytes=65536, on_spawn=spawned,
                                           process_ownership=ownership if lease is not None else None)
        if collector is not None and gpu_sampler is not None:
            collector.poll_once(gpu_sampler, timestamp=clock())
        with interprocess_lock(Path(str(path) + ".lock"), required=True):
            row = _read(path)
            secret_names = sorted(key for key, value in os.environ.items() if is_secret_env(key, value))
            public_env = {key: redact_output_tail(value, entropy=True, env=os.environ)
                          for key, value in os.environ.items() if not is_secret_env(key, value)}
            row.update({"status": "failed" if rc or timed_out else "succeeded",
                        "exit_code": rc, "timed_out": bool(timed_out), "process_exited": True,
                        "lease_released": None if lease is None else False,
                        "finished_at": time.time(),
                        "stdout_tail": redact_output_tail(out, entropy=True, env=os.environ),
                        "stderr_tail": redact_output_tail(err, entropy=True, env=os.environ),
                        "environment": public_env, "secret_env_names": secret_names,
                        "devices": lease.physical_ids if lease is not None else []})
            _write(path, row)
    except BaseException as exc:
        if path.exists():
            if not spawn_started and isinstance(exc, ExternalAttemptRefusal):
                with interprocess_lock(Path(str(path) + ".lock"), required=True):
                    current = _read(path)
                    if current.get("status") == "claimed":
                        path.unlink(missing_ok=True)
            else:
                _mark_unknown(path, _read(path), redact_output_tail(
                    f"{type(exc).__name__}: {exc}", entropy=True, env=os.environ))
        if isinstance(exc, ExternalAttemptRefusal):
            raise
        raise ExternalAttemptRefusal("spawn_failed", redact_output_tail(
            f"external attempt failed before terminal: {exc}", entropy=True, env=os.environ)) from exc
    finally:
        if lease_allocator is not None:
            lease_allocator.cancel_pending()
        if lease is not None:
            while process_ownership_alive(ownership):
                sleep(0.1)
            lease.release()
            lease_released_at = max(lease_acquired_at or queue_started_at, clock())
            from looplab.harness.gpu_telemetry import integrate_device_reservations
            res_info = integrate_device_reservations([{
                "devices": list(lease.physical_ids),
                "queued_at": queue_started_at,
                "acquired_at": lease_acquired_at if lease_acquired_at is not None else queue_started_at,
                "released_at": lease_released_at,
            }])
            telemetry_summary = None
            if collector is not None:
                collector.record_reservation(
                    queued_at=queue_started_at,
                    acquired_at=lease_acquired_at if lease_acquired_at is not None else queue_started_at,
                    released_at=lease_released_at,
                    devices=list(lease.physical_ids),
                )
                telemetry_summary = collector.summarize()
            if path.exists():
                with interprocess_lock(Path(str(path) + ".lock"), required=True):
                    row = _read(path)
                    if row:
                        row["lease_released"] = True
                        row["gpu_hours"] = res_info["gpu_hours"]
                        row["queue_wait_seconds"] = res_info["queue_wait_seconds"]
                        if telemetry_summary is not None:
                            row["gpu_telemetry"] = telemetry_summary
                        row.setdefault("devices", lease.physical_ids)
                        _write(path, row)
            if on_lease_released is not None:
                on_lease_released()
    return {**row, "replayed": False, "spawned": True}
