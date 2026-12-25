"""Universal versioned artifact receipts and deterministic report bundles."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
from typing import Any

from looplab.core.ports import ArtifactStore
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

OUTPUT_RECEIPT_SCHEMA_ID = "looplab.output-receipt/v1"
REPORT_BUNDLE_SCHEMA_ID = "looplab.report-bundle/v1"
REPORT_CARD_SCHEMA_ID = "looplab.report-card/v1"
MAX_OUTPUT_RECEIPT_BYTES = 5 * 1024

_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_VALID_MEASUREMENTS = frozenset({
    d.MeasurementValidity.VALID_OBSERVED,
    d.MeasurementValidity.VALID_PROTECTED,
    "VALID_OBSERVED",
    "VALID_PROTECTED",
})
_SUCCESS_STATES = frozenset({
    d.AttemptState.SUCCEEDED,
    d.AttemptState.REUSED,
    "SUCCEEDED",
    "REUSED",
})


def _is_finite_number(value: object) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def _utc_iso(now: datetime | None = None) -> str:
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return stamp.isoformat().replace("+00:00", "Z")


def validate_output_receipt(data: object) -> dict[str, Any]:
    """Validate a lightweight (< 5 KiB) looplab.output-receipt/v1 pointer to an external artifact."""
    if not isinstance(data, Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Output receipt must be a JSON object")
    encoded = d.canonical_json(data)
    if len(encoded) >= MAX_OUTPUT_RECEIPT_BYTES:
        raise ProtocolError(
            ErrorCode.INVALID_REQUEST,
            f"Output receipt exceeds {MAX_OUTPUT_RECEIPT_BYTES} byte CAS receipt limit",
        )
    if data.get("schema") != OUTPUT_RECEIPT_SCHEMA_ID:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Expected schema {OUTPUT_RECEIPT_SCHEMA_ID!r}")
    output_name = data.get("output_name")
    if not isinstance(output_name, str) or not output_name.strip() or len(output_name) > 128:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Output receipt requires a nonempty output_name")
    size_bytes = data.get("bytes")
    if type(size_bytes) is not int or size_bytes < 0:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Output receipt requires nonnegative integer bytes")
    digest = data.get("sha256")
    if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Output receipt requires a 64-hex lowercase sha256")
    local_uri = data.get("local_uri")
    durable_uri = data.get("durable_uri")
    if local_uri is None and durable_uri is None:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Output receipt requires local_uri or durable_uri")
    for uri_key in ("local_uri", "durable_uri"):
        val = data.get(uri_key)
        if val is not None and (not isinstance(val, str) or not val.strip() or "\0" in val):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Output receipt has invalid {uri_key}")
    for int_key in ("protocol_rev", "run_no", "step", "expected_steps"):
        val = data.get(int_key)
        if val is not None and (type(val) is not int or val < 0):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Output receipt has invalid integer {int_key}")
    if "metadata" in data and data["metadata"] is not None and not isinstance(data["metadata"], Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Output receipt metadata must be a mapping")
    return json.loads(encoded.decode("utf-8"))


def build_output_receipt(
    *,
    output_name: str,
    size_bytes: int,
    digest: str,
    local_uri: str | None = None,
    durable_uri: str | None = None,
    study_id: str | None = None,
    protocol_rev: int | None = None,
    experiment_id: str | None = None,
    attempt_id: str | None = None,
    stage_id: str | None = None,
    run_no: int | None = None,
    invocation_key: str | None = None,
    source_digest: str | None = None,
    applied_config_digest: str | None = None,
    object_version: str | None = None,
    step: int | None = None,
    expected_steps: int | None = None,
    verification_scope: str = "local_sha256",
    verified_at_utc: str | None = None,
    metadata: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """Build and validate a canonical looplab.output-receipt/v1 record."""
    record: dict[str, Any] = {
        "schema": OUTPUT_RECEIPT_SCHEMA_ID,
        "study_id": study_id,
        "protocol_rev": protocol_rev,
        "experiment_id": experiment_id,
        "attempt_id": attempt_id,
        "stage_id": stage_id,
        "run_no": run_no,
        "invocation_key": invocation_key,
        "source_digest": source_digest,
        "applied_config_digest": applied_config_digest,
        "output_name": output_name,
        "local_uri": local_uri,
        "durable_uri": durable_uri,
        "object_version": object_version,
        "bytes": size_bytes,
        "sha256": digest.lower(),
        "step": step,
        "expected_steps": expected_steps,
        "verification_scope": verification_scope,
        "verified_at_utc": verified_at_utc or _utc_iso(),
    }
    if metadata:
        record["metadata"] = dict(metadata)
    return validate_output_receipt(record)


def _strip_local_uri_scheme(uri: str) -> Path | None:
    """Resolve plain filesystem paths or local URI paths without triggering external network calls."""
    if uri.startswith(("s3://", "gs://", "http://", "https://")):
        return None
    if uri.startswith("local://"):
        return Path(uri.removeprefix("local://"))
    scheme_sep = uri.find("://")
    if scheme_sep != -1:
        if uri[:scheme_sep].lower() == "file":
            return Path(uri[scheme_sep + 3:])
        return None
    return Path(uri)


def verify_output_receipt_local(receipt: Mapping[str, object], *, check_hash: bool = True) -> bool:
    """Verify that a local or durable filesystem target in an output receipt matches bytes and SHA-256."""
    validated = validate_output_receipt(receipt)
    candidates = [
        path for raw in (validated.get("durable_uri"), validated.get("local_uri"))
        if isinstance(raw, str) and (path := _strip_local_uri_scheme(raw)) is not None
    ]
    if not candidates:
        return False
    for target in candidates:
        if not target.is_file():
            continue
        if target.stat().st_size != validated["bytes"]:
            return False
        if check_hash:
            hasher = sha256()
            with target.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    hasher.update(chunk)
            if hasher.hexdigest() != validated["sha256"]:
                return False
        return True
    return False


def validate_report_bundle(bundle: object) -> dict[str, Any]:
    """Validate a universal looplab.report-bundle/v1 envelope, enforcing null for unmeasured metrics."""
    if not isinstance(bundle, Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Report bundle must be a JSON object")
    encoded = d.canonical_json(bundle)
    if bundle.get("schema") != REPORT_BUNDLE_SCHEMA_ID:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Expected schema {REPORT_BUNDLE_SCHEMA_ID!r}")
    required = (
        "schema", "study_id", "protocol_rev", "eval_contract_id", "producer_attempt_id",
        "measurement_validity", "metrics_summary", "receipt_refs", "missing_evidence", "domain_extensions",
    )
    missing = [key for key in required if key not in bundle]
    if missing:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Report bundle missing required fields: {missing}")
    if not isinstance(bundle["metrics_summary"], Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "metrics_summary must be a mapping")
    for metric_name, entry in bundle["metrics_summary"].items():
        if not isinstance(entry, Mapping) or "value" not in entry:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Invalid metric summary entry for {metric_name!r}")
        val = entry["value"]
        if val is not None and not _is_finite_number(val):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Metric {metric_name!r} value must be finite or null")
        delta = entry.get("delta_vs_ctrl")
        if delta is not None and not _is_finite_number(delta):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Metric {metric_name!r} delta must be finite or null")
        ci95 = entry.get("ci95")
        if ci95 is not None and (
            not isinstance(ci95, (list, tuple)) or len(ci95) != 2
            or not all(_is_finite_number(x) for x in ci95)
        ):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Metric {metric_name!r} ci95 must be [lo, hi] or null")
    if not isinstance(bundle["receipt_refs"], Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "receipt_refs must be a mapping")
    if not isinstance(bundle["missing_evidence"], (list, tuple)):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "missing_evidence must be a list")
    if not isinstance(bundle["domain_extensions"], Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "domain_extensions must be a mapping")
    if "contracts_summary" in bundle and not isinstance(bundle["contracts_summary"], Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "contracts_summary must be a mapping")
    return json.loads(encoded.decode("utf-8"))


def build_report_bundle(
    snapshot: object,
    attempt_id: str,
    *,
    artifacts: ArtifactStore | None = None,
    access: d.AccessContext | None = None,
    extensions: Mapping[str, object] | None = None,
    changed_files: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Deterministically build a universal looplab.report-bundle/v1 from authority state and verified receipts."""
    wire = d.to_wire(snapshot)
    if not isinstance(wire, Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Snapshot must serialize to a mapping")
    attempts = {row["attempt_id"]: row for row in wire.get("attempts", ())}
    if attempt_id not in attempts:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Attempt {attempt_id!r} is unavailable in snapshot")
    attempt = attempts[attempt_id]
    study_id = attempt["study_id"]
    experiments = {row["experiment_id"]: row for row in wire.get("experiments", ())}
    experiment = experiments.get(attempt["experiment_id"])
    if experiment is None:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Experiment for attempt {attempt_id!r} is unavailable")
    contract = experiment.get("eval_contract") if isinstance(experiment.get("eval_contract"), Mapping) else {}
    contract_id = str(contract.get("eval_contract_id", ""))
    endpoint = str(contract.get("endpoint", ""))
    direction = str(contract.get("direction", "max"))

    def resolve_effective_eval(target: Mapping[str, Any]) -> Mapping[str, Any]:
        if target.get("measurement_validity") in _VALID_MEASUREMENTS:
            return target
        target_id = target["attempt_id"]
        eval_children = [
            row for row in attempts.values()
            if row.get("study_id") == study_id
            and row.get("attempt_kind") == "eval"
            and row.get("parent_attempt_id") == target_id
            and row.get("state") in _SUCCESS_STATES
            and row.get("measurement_validity") in _VALID_MEASUREMENTS
            and experiments.get(row["experiment_id"], {}).get("eval_contract") == contract
        ]
        if eval_children:
            return max(eval_children, key=lambda r: (r.get("attempt_no", 1), r["attempt_id"]))
        return target

    # Resolve best verified evaluation (either on this attempt or on a settled child SubmitEval).
    eval_attempt = resolve_effective_eval(attempt)
    validity = str(eval_attempt.get("measurement_validity", "NOT_MEASURED"))
    raw_metrics = eval_attempt.get("metrics") if isinstance(eval_attempt.get("metrics"), Mapping) else {}

    # Find matching control baseline under the identical contract and validity level (including child SubmitEval).
    control_exp_id = experiment.get("control_exp_id")
    control_attempt: Mapping[str, Any] | None = None
    control_eval_attempt: Mapping[str, Any] | None = None
    if control_exp_id:
        control_pairs: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
        for row in attempts.values():
            if (
                row.get("study_id") == study_id
                and row.get("experiment_id") == control_exp_id
                and row.get("state") in _SUCCESS_STATES
                and experiments.get(row["experiment_id"], {}).get("eval_contract") == contract
            ):
                eff_ctrl = resolve_effective_eval(row)
                if eff_ctrl.get("measurement_validity") == validity:
                    control_pairs.append((row, eff_ctrl))
        if control_pairs:
            control_attempt, control_eval_attempt = max(
                control_pairs, key=lambda pair: (pair[0].get("attempt_no", 1), pair[0]["attempt_id"]),
            )
    control_metrics = (
        control_eval_attempt.get("metrics")
        if control_eval_attempt is not None and isinstance(control_eval_attempt.get("metrics"), Mapping)
        else {}
    )

    missing_evidence: list[str] = []
    if validity not in _VALID_MEASUREMENTS:
        missing_evidence.append("valid_observed_measurement")

    metric_keys = sorted(set(raw_metrics) | ({endpoint} if endpoint else set()))
    metrics_summary: dict[str, dict[str, Any]] = {}
    for key in metric_keys:
        raw_val = raw_metrics.get(key)
        val = raw_val if _is_finite_number(raw_val) else None
        if val is None and key == endpoint:
            missing_evidence.append(f"metric:{endpoint}")
        delta: float | int | None = None
        if val is not None and control_attempt is not None and _is_finite_number(control_metrics.get(key)):
            raw_diff = val - control_metrics[key]
            if _is_finite_number(raw_diff):
                delta = -raw_diff if (key == endpoint and direction == "min") else raw_diff
        metrics_summary[key] = {
            "value": val,
            "delta_vs_ctrl": delta,
            "ci95": None,
        }
    if control_exp_id and control_attempt is None:
        missing_evidence.append(f"control_baseline:{control_exp_id}")

    # Collect stage receipts (looplab.output-receipt/v1) and benchmark attestations.
    own_stages = [
        row for row in wire.get("stages", ())
        if row.get("attempt_id") in {attempt_id, eval_attempt["attempt_id"]}
    ]
    receipt_refs: dict[str, str] = {}
    benchmark_attestation: dict[str, Any] | None = None
    for stage in sorted(own_stages, key=lambda s: (s.get("run_no", 1), s.get("stage_id", ""))):
        ext = stage.get("external_checkpoint") if isinstance(stage.get("external_checkpoint"), Mapping) else {}
        by_out = ext.get("receipts_by_output")
        if isinstance(by_out, Mapping) and by_out:
            for out_key, rec_info in by_out.items():
                if isinstance(rec_info, Mapping) and rec_info.get("ref"):
                    receipt_refs[str(rec_info.get("output_name") or out_key)] = str(rec_info["ref"])
        elif ext.get("ref") and ext.get("output_name"):
            receipt_refs[str(ext["output_name"])] = str(ext["ref"])
        elif stage.get("output_manifest_ref"):
            receipt_refs[f"stage:{stage['stage_id']}"] = str(stage["output_manifest_ref"])
        if stage.get("role") == "benchmark":
            stage_metrics = stage.get("metrics") if isinstance(stage.get("metrics"), Mapping) else {}
            benchmark_attestation = {
                "stage_id": stage["stage_id"],
                "state": stage["state"],
                "metrics": {k: (v if _is_finite_number(v) else None) for k, v in stage_metrics.items()},
                "receipt_ref": ext.get("ref") or stage.get("output_manifest_ref"),
            }
            if isinstance(ext.get("metadata"), Mapping):
                benchmark_attestation["metadata"] = dict(ext["metadata"])

    if artifacts is not None and access is not None:
        for stage in own_stages:
            mref = stage.get("output_manifest_ref")
            if not isinstance(mref, str) or not _HEX64.fullmatch(mref):
                continue
            try:
                with artifacts.open(d.ArtifactRef(mref), None, access) as stream:
                    manifest = json.loads(stream.read(2 * 1024 * 1024))
                outputs = manifest.get("outputs", {}) if isinstance(manifest, Mapping) else {}
                for out_name, tree in outputs.items():
                    entries = tree.get("entries", ()) if isinstance(tree, Mapping) else ()
                    if len(entries) == 1 and entries[0].get("sha256"):
                        blob_sha = entries[0]["sha256"]
                        with artifacts.open(d.ArtifactRef(blob_sha), None, access) as blob_stream:
                            raw_bytes = blob_stream.read(MAX_OUTPUT_RECEIPT_BYTES)
                        if len(raw_bytes) < MAX_OUTPUT_RECEIPT_BYTES:
                            parsed = json.loads(raw_bytes.decode("utf-8"))
                            if isinstance(parsed, Mapping) and parsed.get("schema") == OUTPUT_RECEIPT_SCHEMA_ID:
                                receipt_refs[str(parsed.get("output_name") or out_name)] = blob_sha
            except (OSError, ValueError, TypeError, ProtocolError):
                continue

    git_prov = dict(attempt.get("git_provenance") or {})
    git_block: dict[str, Any] = {
        "git_head_sha": git_prov.get("git_head_sha"),
        "git_branch": git_prov.get("git_branch"),
        "git_dirty": git_prov.get("git_dirty"),
        "changed_files": list(changed_files),
        "launch_overrides": dict(attempt.get("launch_overrides") or {}),
    }
    parents = list(attempt.get("parent_attempt_ids") or ())
    if not parents and attempt.get("parent_attempt_id"):
        parents = [attempt["parent_attempt_id"]]

    sci_assessment = str(attempt.get("scientific_assessment", "PENDING"))
    if sci_assessment == "PENDING" and eval_attempt.get("scientific_assessment", "PENDING") != "PENDING":
        sci_assessment = str(eval_attempt["scientific_assessment"])
    impl_assessment = str(attempt.get("implementation_assessment", "NOT_CHECKED"))
    eval_impl = str(eval_attempt.get("implementation_assessment", "NOT_CHECKED"))
    if impl_assessment == "NOT_CHECKED" and eval_impl != "NOT_CHECKED":
        impl_assessment = eval_impl

    # Build multi-contract contracts_summary across revision.eval_contracts (both in-DAG score stages & child SubmitEval).
    revisions = wire.get("revisions", ())
    attempt_rev = int(attempt.get("protocol_rev", 1))
    rev_obj = next(
        (
            row for row in revisions
            if row.get("study_id") == study_id and int(row.get("protocol_rev", 0)) == attempt_rev
        ),
        None,
    )
    rev_contracts_list: list[Mapping[str, Any]] = []
    if isinstance(rev_obj, Mapping) and isinstance(rev_obj.get("eval_contracts"), list):
        rev_contracts_list.extend(c for c in rev_obj["eval_contracts"] if isinstance(c, Mapping))
    if contract and not any(c.get("eval_contract_id") == contract_id for c in rev_contracts_list):
        rev_contracts_list.insert(0, contract)

    all_stages = wire.get("stages", ())

    def _find_contract_score(target_aid: str, target_cid: str) -> tuple[str | None, str, Mapping[str, Any]]:
        ref = f"contract:{target_cid}"
        direct_scores = [
            s for s in all_stages
            if s.get("attempt_id") == target_aid
            and s.get("role") == "score"
            and s.get("state") in _SUCCESS_STATES
            and isinstance(s.get("spec"), Mapping)
            and s["spec"].get("evaluator_ref") == ref
            and isinstance(s.get("metrics"), Mapping)
            and s["metrics"]
        ]
        if direct_scores:
            chosen = max(direct_scores, key=lambda s: (s.get("run_no", 1), s.get("stage_id", "")))
            return str(chosen.get("stage_id") or ""), "VALID_OBSERVED", chosen["metrics"]
        child_evals = [
            row for row in attempts.values()
            if row.get("study_id") == study_id
            and row.get("attempt_kind") == "eval"
            and row.get("parent_attempt_id") == target_aid
            and row.get("state") in _SUCCESS_STATES
            and row.get("measurement_validity") in _VALID_MEASUREMENTS
            and isinstance(experiments.get(row["experiment_id"], {}).get("eval_contract"), Mapping)
            and experiments[row["experiment_id"]]["eval_contract"].get("eval_contract_id") == target_cid
        ]
        if child_evals:
            chosen_eval = max(child_evals, key=lambda r: (r.get("attempt_no", 1), r["attempt_id"]))
            child_score_stage = next(
                (
                    s for s in all_stages
                    if s.get("attempt_id") == chosen_eval["attempt_id"]
                    and s.get("role") == "score"
                    and s.get("state") in _SUCCESS_STATES
                ),
                None,
            )
            sid = str(child_score_stage["stage_id"]) if child_score_stage is not None else chosen_eval["attempt_id"]
            c_metrics = chosen_eval.get("metrics") if isinstance(chosen_eval.get("metrics"), Mapping) else {}
            return sid, str(chosen_eval.get("measurement_validity", "VALID_OBSERVED")), c_metrics
        return None, "NOT_MEASURED", {}

    contracts_summary: dict[str, dict[str, Any]] = {}
    for c_row in rev_contracts_list:
        cid = str(c_row.get("eval_contract_id") or "").strip()
        if not cid:
            continue
        c_ep = str(c_row.get("endpoint") or "")
        c_dir = str(c_row.get("direction") or "max")
        sid, c_val_status, c_metrics = _find_contract_score(attempt_id, cid)
        if sid is None:
            continue
        ep_raw = c_metrics.get(c_ep) if c_ep else None
        ep_val = ep_raw if _is_finite_number(ep_raw) else None
        c_delta: float | int | None = None
        if ep_val is not None and control_exp_id:
            ctrl_candidates = [
                row for row in attempts.values()
                if row.get("study_id") == study_id
                and row.get("experiment_id") == control_exp_id
                and row.get("attempt_kind") != "eval"
                and row.get("state") in _SUCCESS_STATES
            ]
            if ctrl_candidates:
                latest_ctrl = max(ctrl_candidates, key=lambda r: (r.get("attempt_no", 1), r["attempt_id"]))
                _, _, ctrl_c_metrics = _find_contract_score(latest_ctrl["attempt_id"], cid)
                ctrl_ep_raw = ctrl_c_metrics.get(c_ep) if c_ep else None
                if _is_finite_number(ctrl_ep_raw):
                    diff = ep_val - ctrl_ep_raw
                    if _is_finite_number(diff):
                        c_delta = -diff if c_dir == "min" else diff
        contracts_summary[cid] = {
            "stage_id": sid,
            "endpoint": c_ep,
            "direction": c_dir,
            "value": ep_val,
            "delta_vs_ctrl": c_delta,
            "measurement_validity": c_val_status,
            "metrics": {k: v for k, v in c_metrics.items() if _is_finite_number(v)},
        }

    bundle: dict[str, Any] = {
        "schema": REPORT_BUNDLE_SCHEMA_ID,
        "study_id": study_id,
        "wave_id": experiment.get("wave_id"),
        "protocol_rev": int(attempt.get("protocol_rev", 1)),
        "eval_contract_id": contract_id,
        "control_exp_id": control_exp_id,
        "producer_attempt_id": attempt_id,
        "eval_attempt_id": eval_attempt["attempt_id"] if validity in _VALID_MEASUREMENTS else None,
        "parent_attempt_ids": parents,
        "git_provenance": git_block,
        "measurement_validity": validity,
        "scientific_assessment": sci_assessment,
        "implementation_assessment": impl_assessment,
        "metrics_summary": metrics_summary,
        "contracts_summary": contracts_summary,
        "benchmark_attestation": benchmark_attestation,
        "receipt_refs": receipt_refs,
        "missing_evidence": sorted(dict.fromkeys(missing_evidence)),
        "domain_extensions": dict(extensions or {}),
    }
    return validate_report_bundle(bundle)


__all__ = [
    "MAX_OUTPUT_RECEIPT_BYTES",
    "OUTPUT_RECEIPT_SCHEMA_ID",
    "REPORT_BUNDLE_SCHEMA_ID",
    "REPORT_CARD_SCHEMA_ID",
    "build_output_receipt",
    "build_report_bundle",
    "validate_output_receipt",
    "validate_report_bundle",
    "verify_output_receipt_local",
]
