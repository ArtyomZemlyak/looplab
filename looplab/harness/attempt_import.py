"""Offline registration of completed external attempts."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
from pathlib import Path

from looplab.core.atomicio import atomic_write_text
from looplab.core.pathsafe import is_reparse
from looplab.core.redact import bounded_redacted_tree
from looplab.events.eventstore import EventStore
from looplab.events.invalidation import invalidated
from looplab.harness.external_attempts import ExternalAttemptRefusal, _digest, _read, _write
from looplab.engine.run_lifecycle import offline_run


def _validate(manifest: dict, base: Path) -> dict:
    if not isinstance(manifest, dict) or type(manifest.get("version")) is not int \
            or manifest["version"] != 1:
        raise ExternalAttemptRefusal("manifest_invalid", "expected an import manifest version 1")
    attempt = manifest.get("attempt_id")
    exit_code = manifest.get("exit_code")
    hours = manifest.get("gpu_hours")
    artifacts = manifest.get("artifacts", [])
    metrics = manifest.get("metrics", {})
    config = manifest.get("config")
    if (not isinstance(attempt, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", attempt)
            or type(exit_code) is not int
            or (hours is not None and (type(hours) not in (int, float)
                                       or not math.isfinite(hours) or hours < 0))
            or not isinstance(artifacts, list)
            or not isinstance(metrics, dict)
            or (config is not None and not isinstance(config, dict))):
        raise ExternalAttemptRefusal("manifest_invalid", "invalid attempt identity, exit or cost")
    verified = {}
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise ExternalAttemptRefusal("artifact_invalid", "expected an artifact object")
        name, digest = artifact.get("path"), artifact.get("sha256")
        if (not isinstance(name, str) or not name or Path(name).is_absolute()
                or ".." in Path(name).parts or name in verified
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ExternalAttemptRefusal("artifact_invalid", "invalid artifact path or SHA256")
        try:
            path = (base / name).resolve(strict=True)
            if not path.is_relative_to(base) or not path.is_file():
                raise ValueError("artifact must be a regular file beneath the manifest directory")
            with path.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
        except (OSError, ValueError) as exc:
            raise ExternalAttemptRefusal("artifact_unavailable", "artifact is unavailable") from exc
        if not hmac.compare_digest(actual, digest):
            raise ExternalAttemptRefusal("artifact_mismatch", "artifact SHA256 does not match")
        verified[name] = digest
    result = {"version": 1, "attempt_id": attempt, "exit_code": exit_code, "gpu_hours": hours,
              "artifacts": verified, "metrics": metrics,
              "status": "succeeded" if exit_code == 0 else "failed", "mode": "imported",
              "trust": "artifact_verified" if verified else "external_claimed"}
    if config is not None:
        result["config"] = config
    if "job_role" in manifest:
        if not isinstance(manifest["job_role"], str) or not manifest["job_role"].strip():
            raise ExternalAttemptRefusal("manifest_invalid", "invalid import job_role")
        result["job_role"] = manifest["job_role"].strip()
    if "evaluation_contract" in manifest and manifest["evaluation_contract"] is not None:
        from pydantic import ValidationError
        from looplab.harness import evaluation_faithfulness as faithfulness
        try:
            if not isinstance(manifest["evaluation_contract"], dict):
                raise ValueError("evaluation_contract must be an object")
            contract_obj = faithfulness.EvaluationContract.model_validate(manifest["evaluation_contract"])
        except (TypeError, ValueError, ValidationError) as exc:
            raise ExternalAttemptRefusal("evaluation_contract_invalid", str(exc)) from exc
        prelim = faithfulness.verify(
            contract_obj,
            job_role=result.get("job_role"),
            expected_direction=None,
            execution_integrity_verified=None,
        )
        if prelim.get("status") == "rejected":
            raise ExternalAttemptRefusal(
                "evaluation_contract_rejected",
                str(prelim.get("reason") or "evaluation contract rejected"),
            )
        result["evaluation_contract"] = contract_obj.model_dump()
    for field in ("name", "idempotency_key"):
        if field in manifest:
            value = manifest[field]
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value):
                raise ExternalAttemptRefusal("manifest_invalid", f"invalid import {field}")
            result[field if field == "name" else "key_digest"] = (
                value if field == "name" else _digest(value))
    signature = manifest.get("evaluator_signature")
    evidence = manifest.get("evidence")
    if "evidence" in manifest:
        if (not isinstance(evidence, dict) or not evidence
                or set(evidence) - {"artifacts_durable", "gate_verdict", "publication_verified"}
                or any(type(evidence[k]) is not bool
                       for k in ("artifacts_durable", "publication_verified") if k in evidence)
                or ("gate_verdict" in evidence and evidence["gate_verdict"] not in
                    ("PASS", "FAIL", "UNKNOWN"))
                or signature is None):
            raise ExternalAttemptRefusal("evidence_invalid", "expected signed status evidence")
        result["evidence"] = evidence
    if signature is not None:
        key = os.environ.get("LOOPLAB_INGEST_EVALUATOR_KEY")
        if (not key or not verified or not isinstance(signature, str)
                or re.fullmatch("[0-9a-f]{64}", signature) is None
                or not hmac.compare_digest(signature, hmac.digest(
                    key.encode(), _digest(result).encode(), "sha256").hex())):
            raise ExternalAttemptRefusal("evaluator_unverified", "evaluator signature is unverified")
        result["trust"] = "evaluator_verified"
    return result


def _path_is_reparse(path: Path) -> bool:
    try:
        return is_reparse(path.lstat())
    except FileNotFoundError:
        return False


def ingest_attempt(manifest_path: Path, run_dir: Path, *, apply: bool = False) -> dict:
    """Verify a manifest and optionally register it under the run's offline engine lock."""
    try:
        manifest_path = manifest_path.resolve(strict=True)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"),
                              parse_constant=lambda value: _reject_number(value))
        if _path_is_reparse(run_dir):
            raise ValueError("destination run directory cannot be a symlink")
        run_dir = run_dir.resolve(strict=True)
        if not run_dir.is_dir():
            raise ValueError("destination is not a directory")
    except (OSError, ValueError) as exc:
        raise ExternalAttemptRefusal("manifest_unavailable", "cannot read import manifest or run") from exc
    with offline_run(run_dir, hold=apply) as refusal:
        if refusal:
            raise ExternalAttemptRefusal("run_not_offline", refusal)
        result = _validate(manifest, manifest_path.parent)
        digest = _digest(result)
        path = run_dir / "imported-attempts" / f"{_digest(result['attempt_id'])}.json"
        if _path_is_reparse(path.parent) or _path_is_reparse(path):
            raise ExternalAttemptRefusal("manifest_unavailable",
                                         "imported-attempts cannot traverse a symlink")
        existing = _read(path)
        if existing and existing["request_digest"] != digest:
            raise ExternalAttemptRefusal("idempotency_conflict", "attempt already has another manifest")
        row = existing or {**bounded_redacted_tree(result, [65536], [4096], env=os.environ),
                           "request_digest": digest, "process_exited": True,
                           "artifacts_durable": False, "gate_verdict": "unverified",
                           **result.get("evidence", {})}
        ledger = invalidated(EventStore(run_dir / "events.jsonl").read_all())
        if apply and not existing:
            path.parent.mkdir(parents=True, exist_ok=True)
            _write(path, row)
        contract_extras = {}
        if "evaluation_contract" in result:
            from looplab.harness import evaluation_faithfulness as faithfulness
            contract_obj = faithfulness.EvaluationContract.model_validate(result["evaluation_contract"])
            attempt_key = f"import:{result['attempt_id']}"
            sidecar = faithfulness.external_contract_sidecar(path)
            if apply:
                if not existing or not sidecar.is_file():
                    raw_bytes = path.read_bytes()
                    binding = faithfulness.bind_external_contract(
                        attempt_id=attempt_key,
                        origin="ingest",
                        attempt_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                        contract=contract_obj,
                    )
                    atomic_write_text(sidecar, json.dumps(binding, sort_keys=True), mode=0o600)
                else:
                    binding = json.loads(sidecar.read_text(encoding="utf-8"))
                contract_extras = {
                    "evaluation_contract_binding": binding,
                    "evaluation_contract_verdict": faithfulness.external_receipt_verdict(
                        path, binding, observed_digests={}
                    ),
                }
            else:
                virtual_sha = hashlib.sha256(json.dumps(row, sort_keys=True).encode("utf-8")).hexdigest()
                binding = faithfulness.bind_external_contract(
                    attempt_id=attempt_key,
                    origin="ingest",
                    attempt_sha256=virtual_sha,
                    contract=contract_obj,
                )
                contract_extras = {
                    "evaluation_contract_binding": binding,
                    "evaluation_contract_verdict": faithfulness.external_verdict(
                        binding,
                        attempt_id=attempt_key,
                        attempt_sha256=virtual_sha,
                        observed_digests={},
                        job_role=row.get("job_role"),
                    ),
                }
        return {**row, "replayed": bool(existing), "applied": apply,
                "evidence_status": ledger.get(f"import:{result['attempt_id']}"),
                **contract_extras}


def _reject_number(value: str):
    raise ValueError(f"{value} is outside JSON")
