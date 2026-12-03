"""Resumable, operator-authored fork/join command pipelines."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from looplab.core.admission_registry import AdmissionRefusal, check_pre_lease_admission
from looplab.core.artifact_manifest import verify_file
from looplab.core.atomicio import atomic_write_text, file_identity
from looplab.core.gate_contract import canonical_digest
from looplab.core.jsonutil import strict_json_loads
from looplab.events.eventstore import interprocess_lock
from looplab.harness.external_attempts import ExternalAttemptRefusal, _gpu_request, wrap_command


def _graph(manifest: dict) -> dict:
    if not isinstance(manifest, dict):
        raise ValueError("stage DAG manifest must be an object")
    stages = manifest.get("stages")
    if manifest.get("version") != 1 or not isinstance(stages, list) or not 1 <= len(stages) <= 512:
        raise ValueError("stage DAG requires a v1 manifest with 1 to 512 stages")
    graph = {}
    written = set()
    for stage in stages:
        if not isinstance(stage, dict):
            raise ValueError("stage must be an object")
        stage_id, deps, argv = stage.get("id"), stage.get("needs", []), stage.get("argv")
        outputs = stage.get("outputs")
        if (not isinstance(stage_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", stage_id)
                or stage_id in graph or not isinstance(deps, list)
                or any(not isinstance(dep, str) for dep in deps)
                or len(set(deps)) != len(deps) or not isinstance(argv, list) or not argv
                or any(not isinstance(arg, str) or "\x00" in arg for arg in argv)
                or not isinstance(outputs, list) or not outputs):
            raise ValueError("invalid or duplicate stage declaration")
        for path in outputs:
            if (not isinstance(path, str) or not path or Path(path).is_absolute()
                    or ".." in Path(path).parts or Path(path).as_posix() != path
                    or path == "." or any(Path(path).is_relative_to(other)
                                             or Path(other).is_relative_to(path) for other in written)):
                raise ValueError("stage output paths must be unique and relative")
            written.add(path)
        graph[stage_id] = {**stage, "needs": deps, "outputs": outputs}
    remaining = set(graph)
    passed = set()
    while remaining:
        ready = {name for name in remaining if set(graph[name]["needs"]) <= passed}
        if not ready:
            raise ValueError("stage dependencies are missing or cyclic")
        remaining -= ready
        passed |= ready
    return graph


def _files(root: Path, outputs: list[str]) -> list[dict]:
    rows = []
    for path in outputs:
        file = root / path
        if file.resolve(strict=True) != file:
            raise ValueError("stage output must stay beneath the workspace without symlinks")
        if file.is_dir():
            entries = []
            for child in sorted(file.rglob("*")):
                relative = child.relative_to(file).as_posix()
                if child.is_symlink():
                    raise ValueError("directory outputs cannot contain symlinks")
                if child.is_dir():
                    entries.append({"directory": relative})
                else:
                    entries.extend(_files(file, [relative]))
            rows.append({"path": path, "kind": "directory", "sha256": canonical_digest(entries)})
        elif file.is_file():
            with file.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            rows.append({"path": path, "sha256": digest})
        else:
            raise ValueError("stage output must be a regular file or directory")
    return rows


def _read_receipt(path: Path) -> dict | None:
    try:
        row = strict_json_loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if not isinstance(row, dict):
        raise ValueError("invalid producer receipt")
    return row


def _receipt_valid(row, signature, outputs, root):
    artifacts = row.get("artifacts", [])
    if row.get("input_sha256") != signature or row.get("status") != "succeeded":
        return False
    try:
        if ([entry["path"] for entry in artifacts] != outputs
                or row.get("producer_sha256") != canonical_digest(
                    {"input": signature, "outputs": artifacts})):
            return False
        return artifacts == _files(root, outputs)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def _output_identity(root, outputs):
    identities = {}
    for output in outputs:
        path = root / output
        try:
            stat = list(file_identity(path.stat()))
            identities[output] = [stat, _files(root, [output])] if path.is_dir() else stat
        except FileNotFoundError:
            identities[output] = None
    return identities


def run_stage_dag(manifest: dict, workspace: Path, journal: Path, *, parallel: int = 4,
                  runner=wrap_command, admission_registry=None) -> dict:
    """Execute ready stages and reuse a producer only with verified matching inputs and outputs."""
    if type(parallel) is not int or not 1 <= parallel <= 32:
        raise ValueError("parallel limit must be within 1..32")
    graph = _graph(manifest)
    dimensions = ("cpu_cores", "ram_mb", "tmpfs_mb")

    def resources(mapping):
        if not isinstance(mapping, dict) or set(mapping) - set(dimensions):
            raise ValueError("invalid stage resource envelope")
        if any(type(value) is not int or value < 0 for value in mapping.values()):
            raise ValueError("resource values must be nonnegative integers")
        return mapping

    limits = resources(manifest.get("resources", {}))
    requests = {name: resources(stage.get("resources", {})) for name, stage in graph.items()}
    for name, stage in graph.items():
        if any(requests[name].get(key, 0) > limit for key, limit in limits.items()):
            raise ValueError(f"stage {name} exceeds the pipeline resource envelope")
        if stage.get("role", name) in {"bootstrap", "archive", "publish", "prepare"}:
            if _gpu_request(stage.get("gpus", "auto:0")) is not None:
                raise ValueError(f"CPU stage {name} cannot request GPUs")
    workspace = workspace.resolve(strict=True)
    identity = manifest.get("inputs")
    if (not isinstance(identity, dict)
            or not {"dataset_schema", "dataset_cutoff", "checkpoint"} <= identity.keys()):
        raise ValueError("inputs must bind dataset schema, cutoff and checkpoint")
    checkpoint = identity["checkpoint"]
    if checkpoint is not None:
        verify_file(workspace, checkpoint)
    for entry in identity.get("files", []):
        verify_file(workspace, entry)
    journal.mkdir(parents=True, exist_ok=True)
    effective_registry = (admission_registry if admission_registry is not None
                          else manifest.get("admission_registry"))
    completed = {}

    def execute(name):
        stage = graph[name]
        parents = {dep: completed[dep] for dep in stage["needs"]}
        for parent in parents.values():
            artifacts = parent["artifacts"]
            try:
                current_artifacts = _files(workspace, [entry["path"] for entry in artifacts])
            except (OSError, ValueError):
                current_artifacts = None
            if artifacts != current_artifacts:
                return {"status": "blocked", "next_safe_action": "verify_parent_outputs"}
        signature = canonical_digest({"inputs": identity, "stage": stage,
                                      "parents": {k: v["producer_sha256"]
                                                  for k, v in parents.items()}})
        path = journal / f"{name}.json"
        try:
            old = _read_receipt(path)
            if old is not None and old.get("status") not in (
                "started", "succeeded", "failed", "blocked_by_admission"
            ):
                raise ValueError("invalid producer receipt status")
        except (OSError, ValueError):
            return {"status": "outcome_unknown", "next_safe_action": "inspect_producer_receipt"}
        old = old or {}
        if old.get("status") == "started" and (
            old.get("input_sha256") != signature
            or not isinstance(old.get("invocation_key"), str) or not old["invocation_key"]
            or not isinstance(old.get("previous_outputs"), dict)
            or old["previous_outputs"].keys() != set(stage["outputs"])
        ):
            return {"status": "outcome_unknown", "next_safe_action": "reconcile_producer_attempt"}
        if _receipt_valid(old, signature, stage["outputs"], workspace):
            return {**old, "reused": True}
        stage_role = str(stage.get("role") or name)
        h_spec = stage.get("hypothesis") if isinstance(stage.get("hypothesis"), dict) else None
        audit_path = journal / "admission_audit.jsonl"
        if effective_registry is not None:
            try:
                check_pre_lease_admission(
                    effective_registry,
                    stage=stage_role,
                    factors=(h_spec or {}).get("factors"),
                    new_factors=(h_spec or {}).get("new_factors"),
                    operator_override=(h_spec or {}).get("operator_override"),
                    technical_retry=bool((h_spec or {}).get("technical_retry", False)),
                    audit_log=audit_path,
                )
            except AdmissionRefusal as exc:
                row = {"status": "blocked_by_admission", "code": exc.code,
                       "reason": str(exc), "input_sha256": signature}
                atomic_write_text(path, json.dumps(row, sort_keys=True))
                return {**row, "reused": False}
        # Persist an invocation key before admission so a crash can recover the same wrap outcome.
        key = (old.get("invocation_key") if old.get("status") == "started"
               and old.get("input_sha256") == signature else None) or uuid.uuid4().hex
        previous_outputs = (old.get("previous_outputs") if old.get("invocation_key") == key
                            else _output_identity(workspace, stage["outputs"]))
        current = {"status": "started", "input_sha256": signature, "invocation_key": key,
                   "previous_outputs": previous_outputs}
        atomic_write_text(path, json.dumps(current, sort_keys=True))
        try:
            runner_kwargs = {
                "name": name,
                "argv": stage["argv"],
                "run_root": journal / "attempts",
                "cwd": workspace,
                "gpus": stage.get("gpus", "auto:0"),
                "profile": stage.get("profile", "default"),
                "idempotency_key": key,
                "data_slice": identity,
                "stage": stage_role,
            }
            if h_spec is not None:
                runner_kwargs["hypothesis"] = h_spec
            for field in ("source_roots", "evaluator_files", "resolved_config", "env_allowlist",
                          "gpu_groups", "rendezvous_ports", "rendezvous_host", "legacy_mask",
                          "external_score", "evaluation_contract"):
                if field in stage:
                    runner_kwargs[field] = stage[field]
            if effective_registry is not None:
                runner_kwargs["admission_registry"] = effective_registry
                runner_kwargs["admission_audit_log"] = audit_path
            receipt = runner(**runner_kwargs)
            if (not isinstance(receipt, dict) or not isinstance(receipt.get("status"), str)
                    or not receipt["status"]
                    or receipt.get("status") in {"claimed", "running", "outcome_unknown"}
                    or (receipt.get("devices") and receipt.get("lease_released") is not True)):
                # Keep the started marker and the same key. Retrying an uncertain outcome as a
                # new invocation could start another producer while the old one still owns it.
                return {**current, "status": "outcome_unknown", "reused": False,
                        "next_safe_action": "reconcile_producer_attempt"}
            if receipt.get("status") != "succeeded" or receipt.get("exit_code") != 0:
                raise ValueError("stage command failed")
            actual = _output_identity(workspace, stage["outputs"])
            if not isinstance(previous_outputs, dict) or any(
                    actual[name] == previous_outputs.get(name) for name in actual):
                raise ValueError("successful stage did not publish fresh outputs")
            artifacts = _files(workspace, stage["outputs"])
            row = {**current, "status": "succeeded", "artifacts": artifacts,
                   "producer_sha256": canonical_digest({"input": signature, "outputs": artifacts})}
        except AdmissionRefusal as exc:
            row = {"status": "blocked_by_admission", "code": exc.code,
                   "reason": str(exc), "input_sha256": signature}
        except (OSError, ValueError) as exc:
            if isinstance(exc, ExternalAttemptRefusal) and exc.code == "spawn_failed":
                return {**current, "status": "outcome_unknown", "reused": False,
                        "next_safe_action": "reconcile_producer_attempt"}
            row = {**current, "status": "failed", "error_type": type(exc).__name__}
        atomic_write_text(path, json.dumps(row, sort_keys=True))
        return {**row, "reused": False}

    with interprocess_lock(journal / "pipeline.lock", required=True, blocking=False):
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            pending = dict(graph)
            active = {}
            reserved = dict.fromkeys(limits, 0)
            while pending or active:
                for name, stage in list(pending.items()):
                    if len(active) >= parallel:
                        break
                    if any(completed.get(dep, {}).get("status") != "succeeded"
                           for dep in stage["needs"]):
                        continue
                    request = requests[name]
                    if any(reserved[key] + request.get(key, 0) > limit
                           for key, limit in limits.items()):
                        continue
                    for key in reserved:
                        reserved[key] += request.get(key, 0)
                    active[pool.submit(execute, name)] = name
                    del pending[name]
                if not active:
                    break
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in done:
                    name = active.pop(future)
                    for key in reserved:
                        reserved[key] -= requests[name].get(key, 0)
                    completed[name] = future.result()
    return {name: completed.get(name, {"status": "blocked"}) for name in graph}
