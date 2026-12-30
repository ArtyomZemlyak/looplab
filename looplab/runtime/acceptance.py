"""Deterministic stdlib JSON Schema, CAS readback, and wave manifest acceptance verifiers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from hashlib import sha256
import json
from math import isfinite
import re
from threading import RLock
from typing import TYPE_CHECKING

from looplab.adapters.agents.worker_pool import WaveManifest, WorkerPool
from looplab.protocol import dto as d
from looplab.protocol.commands import decode_value

if TYPE_CHECKING:
    from looplab.core.ports import ArtifactStore

_HEX64 = r"^[0-9a-f]{64}$"
_REVIEW_SECRET_LEAK = re.compile(
    r"(?:[A-Z][A-Z0-9_]*_(?:API_KEY|SECRET|TOKEN|PAT|ACCESS_KEY))\s*[:=]\s*\S+|Authorization\s*:\s*Bearer\s+\S+",
    re.IGNORECASE,
)

def evaluate_gate_receipt(
    receipt: Mapping[str, object], required_check_ids: object = None,
) -> dict:
    """Derive completeness and outcome independently from supplied summaries."""
    if not isinstance(receipt, Mapping):
        raise ValueError("Gate receipt must be an object")
    declared = receipt.get("required_check_ids")
    checks = receipt.get("computed_checks")
    if (not isinstance(declared, (list, tuple)) or not declared
        or any(type(item) is not str or not item.strip() for item in declared)
        or len(set(declared)) != len(declared) or not isinstance(checks, Mapping)
        or any(type(item) is not str or not item.strip() for item in checks)):
        raise ValueError("Gate receipt needs distinct required IDs and computed checks")
    expected = required_check_ids
    if (not isinstance(expected, (list, tuple)) or not expected
        or any(type(item) is not str or not item.strip() for item in expected)
        or len(set(expected)) != len(expected)):
        raise ValueError("Invalid frozen required check IDs")
    complete = set(expected) == set(declared) == set(checks)
    statuses = {}
    for key, item in checks.items():
        status = item.get("status") if isinstance(item, Mapping) else item
        statuses[key] = status if status in ("PASS", "FAIL", "MISSING", "UNKNOWN") else "UNKNOWN"
    return {
        "required_check_ids": list(expected),
        "computed_checks": statuses,
        "complete": complete,
        "overall_pass": complete and all(value == "PASS" for value in statuses.values()),
    }


BUILTIN_SCHEMAS: dict[str, dict[str, object]] = {
    "looplab.gate_receipt/v1": {
        "type": "object",
        "required": ["required_check_ids", "computed_checks", "input_digest"],
        "properties": {
            "required_check_ids": {
                "type": "array", "minItems": 1, "uniqueItems": True,
                "items": {"type": "string", "minLength": 1},
            },
            "computed_checks": {"type": "object", "minProperties": 1},
            "overall_pass": {"type": "boolean"},
            "input_digest": {"type": "string", "minLength": 1},
        },
        "additionalProperties": True,
    },
    "looplab.schema_readback/v1": {
        "type": "object",
        "required": ["input_digest"],
        "properties": {
            "input_digest": {"type": "string", "minLength": 1},
            "artifact_ref": {"type": "string", "pattern": _HEX64},
            "summary": {"type": "string"},
            "data": {"type": "object"},
        },
        "additionalProperties": True,
    },
    "looplab.prepare_card/v1": {
        "type": "object",
        "required": ["card_id", "input_digest"],
        "properties": {
            "card_id": {"type": "string", "minLength": 1},
            "input_digest": {"type": "string", "minLength": 1},
            "workspace_ref": {"type": "string", "minLength": 1},
            "artifact_ref": {"type": "string", "pattern": _HEX64},
        },
        "additionalProperties": False,
    },
    "looplab.research-wave/v1": {
        "type": "object",
        "required": ["wave_id"],
        "properties": {
            "wave_id": {"type": "string", "minLength": 1},
            "input_digest": {"type": "string", "minLength": 1},
            "artifact_ref": {"type": "string", "pattern": _HEX64},
            "manifest": {"type": "object"},
        },
        "additionalProperties": False,
    },
    "looplab.output-receipt/v1": {
        "type": "object",
        "required": ["schema", "output_name", "bytes", "sha256"],
        "properties": {
            "schema": {"const": "looplab.output-receipt/v1"},
            "output_name": {"type": "string", "minLength": 1, "maxLength": 128},
            "bytes": {"type": "integer", "minimum": 0},
            "sha256": {"type": "string", "pattern": _HEX64},
            "local_uri": {"type": ["string", "null"]},
            "durable_uri": {"type": ["string", "null"]},
            "step": {"type": ["integer", "null"], "minimum": 0},
            "expected_steps": {"type": ["integer", "null"], "minimum": 0},
            "verification_scope": {"type": ["string", "null"]},
            "verified_at_utc": {"type": ["string", "null"]},
        },
        "additionalProperties": True,
    },
    "looplab.report-bundle/v1": {
        "type": "object",
        "required": [
            "schema", "study_id", "protocol_rev", "eval_contract_id", "producer_attempt_id",
            "measurement_validity", "metrics_summary", "receipt_refs", "missing_evidence", "domain_extensions",
        ],
        "properties": {
            "schema": {"const": "looplab.report-bundle/v1"},
            "study_id": {"type": "string", "minLength": 1},
            "wave_id": {"type": ["string", "null"]},
            "protocol_rev": {"type": "integer", "minimum": 1},
            "eval_contract_id": {"type": "string", "minLength": 1},
            "control_exp_id": {"type": ["string", "null"]},
            "producer_attempt_id": {"type": "string", "minLength": 1},
            "eval_attempt_id": {"type": ["string", "null"]},
            "measurement_validity": {"type": "string", "minLength": 1},
            "metrics_summary": {"type": "object"},
            "contracts_summary": {"type": "object"},
            "benchmark_attestation": {"type": ["object", "null"]},
            "receipt_refs": {"type": "object"},
            "missing_evidence": {"type": "array", "items": {"type": "string"}},
            "domain_extensions": {"type": "object"},
        },
        "additionalProperties": True,
    },
    "looplab.report-card/v1": {
        "type": "object",
        "required": ["bundle_ref", "summary"],
        "properties": {
            "input_digest": {"type": "string", "minLength": 1},
            "bundle_ref": {"type": "string", "pattern": _HEX64},
            "summary": {"type": "string", "minLength": 1},
            "content_ref": {"type": "string", "pattern": _HEX64},
            "attachments": {"type": "array"},
            "publication_draft": {"type": "object"},
            "domain_extensions": {"type": "object"},
        },
        "additionalProperties": True,
    },
    "looplab.report-publication/v1": {
        "type": "object",
        "required": ["target_ref", "version", "validator_passed"],
        "properties": {
            "input_digest": {"type": "string", "minLength": 1},
            "study_id": {"type": "string", "minLength": 1},
            "target_ref": {"type": "string", "minLength": 1},
            "connector_id": {"type": "string", "minLength": 1},
            "version": {"type": "string", "minLength": 1},
            "published_at_utc": {"type": "string", "minLength": 1},
            "covered_attempt_ids": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "validator_passed": {"type": "boolean"},
            "evidence_ref": {"type": "string", "minLength": 1},
            "validation_report_ref": {"type": "string", "minLength": 1},
            "validation_summary": {"type": "object"},
            "notes": {"type": "string"},
        },
        "additionalProperties": True,
    },
    "looplab-review/v1": {
        "type": "object",
        "required": [
            "schema_version", "role", "cycle_id", "round", "input_digest", "session", "findings", "verification_gaps",
        ],
        "properties": {
            "schema_version": {"const": "looplab-review/v1"},
            "role": {"type": "string", "minLength": 1},
            "cycle_id": {"type": "string", "minLength": 1},
            "round": {"type": "integer", "minimum": 1},
            "input_digest": {"type": "string", "pattern": _HEX64},
            "session": {"type": "string", "minLength": 1},
            "findings": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "required": ["claim", "evidence_refs", "scope", "falsifier", "uncertainty"],
                    "properties": {
                        "claim": {"type": "string", "minLength": 1},
                        "evidence_refs": {
                            "type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1},
                        },
                        "scope": {"type": "string", "minLength": 1},
                        "falsifier": {"type": "string", "minLength": 1},
                        "uncertainty": {"type": "string", "minLength": 1},
                    },
                    "additionalProperties": False,
                },
            },
            "verification_gaps": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "accepted_claims": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "rejected_claims": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "next_plan": {"type": "object"},
            "registry_deltas": {"type": ["object", "array"]},
            "rule_proposals": {"type": "array", "items": {"type": "object"}},
        },
        "additionalProperties": False,
    },
}


def _matches_type(value: object, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return type(value) is bool
    if expected == "integer":
        return type(value) is int
    if expected == "number":
        return type(value) in (int, float) and isfinite(value)
    if expected == "string":
        return type(value) is str
    if expected == "array":
        return isinstance(value, (list, tuple))
    if expected == "object":
        return isinstance(value, Mapping)
    raise ValueError(f"Unsupported JSON Schema type {expected!r}")


def validate_json_schema(instance: object, schema: Mapping[str, object], path: str = "$") -> None:
    """Validate a JSON-compatible value against a deterministic JSON Schema subset."""
    if not isinstance(schema, Mapping):
        raise ValueError(f"{path}: schema definition must be an object")
    expected_type = schema.get("type")
    if expected_type is not None:
        allowed = (expected_type,) if isinstance(expected_type, str) else tuple(expected_type)
        if not any(_matches_type(instance, item) for item in allowed):
            raise ValueError(f"{path}: value does not match expected type {expected_type!r}")
    if "const" in schema and instance != schema["const"]:
        raise ValueError(f"{path}: value does not match required constant")
    if "enum" in schema and instance not in schema["enum"]:
        raise ValueError(f"{path}: value is outside allowed enum")
    if "anyOf" in schema:
        branches = schema["anyOf"]
        if not isinstance(branches, (list, tuple)) or not any(
            _try_schema(instance, branch, path) for branch in branches
        ):
            raise ValueError(f"{path}: value did not match anyOf branches")
    if type(instance) is str:
        _validate_string(instance, schema, path)
    elif type(instance) in (int, float):
        _validate_number(instance, schema, path)
    elif isinstance(instance, (list, tuple)):
        _validate_array(instance, schema, path)
    elif isinstance(instance, Mapping):
        _validate_object(instance, schema, path)


def _try_schema(instance: object, schema: object, path: str) -> bool:
    if not isinstance(schema, Mapping):
        return False
    try:
        validate_json_schema(instance, schema, path)
    except ValueError:
        return False
    return True


def _validate_string(value: str, schema: Mapping[str, object], path: str) -> None:
    if "minLength" in schema and len(value) < int(schema["minLength"]):
        raise ValueError(f"{path}: string shorter than minLength")
    if "maxLength" in schema and len(value) > int(schema["maxLength"]):
        raise ValueError(f"{path}: string exceeds maxLength")
    if "pattern" in schema and re.search(str(schema["pattern"]), value) is None:
        raise ValueError(f"{path}: string failed pattern constraint")


def _validate_number(value: int | float, schema: Mapping[str, object], path: str) -> None:
    if not isfinite(value):
        raise ValueError(f"{path}: number must be finite")
    if "minimum" in schema and value < float(schema["minimum"]):
        raise ValueError(f"{path}: number below minimum")
    if "maximum" in schema and value > float(schema["maximum"]):
        raise ValueError(f"{path}: number above maximum")
    if "exclusiveMinimum" in schema and value <= float(schema["exclusiveMinimum"]):
        raise ValueError(f"{path}: number not above exclusiveMinimum")
    if "exclusiveMaximum" in schema and value >= float(schema["exclusiveMaximum"]):
        raise ValueError(f"{path}: number not below exclusiveMaximum")


def _validate_array(items: list[object] | tuple[object, ...], schema: Mapping[str, object], path: str) -> None:
    if "minItems" in schema and len(items) < int(schema["minItems"]):
        raise ValueError(f"{path}: array has fewer than minItems elements")
    if "maxItems" in schema and len(items) > int(schema["maxItems"]):
        raise ValueError(f"{path}: array exceeds maxItems elements")
    if schema.get("uniqueItems") is True:
        encoded = [d.canonical_json(item) for item in items]
        if len(set(encoded)) != len(encoded):
            raise ValueError(f"{path}: array contains duplicate elements")
    item_schema = schema.get("items")
    if isinstance(item_schema, Mapping):
        for index, element in enumerate(items):
            validate_json_schema(element, item_schema, f"{path}[{index}]")


def _validate_object(mapping: Mapping[str, object], schema: Mapping[str, object], path: str) -> None:
    if any(type(key) is not str for key in mapping):
        raise ValueError(f"{path}: object keys must be strings")
    required = schema.get("required", ())
    if isinstance(required, (list, tuple)):
        missing = [field for field in required if field not in mapping]
        if missing:
            raise ValueError(f"{path}: missing required fields {missing}")
    if "minProperties" in schema and len(mapping) < int(schema["minProperties"]):
        raise ValueError(f"{path}: object has fewer than minProperties keys")
    if "maxProperties" in schema and len(mapping) > int(schema["maxProperties"]):
        raise ValueError(f"{path}: object exceeds maxProperties keys")
    properties = schema.get("properties", {})
    additional = schema.get("additionalProperties", True)
    known = set(properties) if isinstance(properties, Mapping) else set()
    for key, value in mapping.items():
        if key in known and isinstance(properties, Mapping):
            sub_schema = properties[key]
            if isinstance(sub_schema, Mapping):
                validate_json_schema(value, sub_schema, f"{path}.{key}")
        elif additional is False:
            raise ValueError(f"{path}.{key}: unexpected field")
        elif isinstance(additional, Mapping):
            validate_json_schema(value, additional, f"{path}.{key}")


def _read_verified_json(
    artifacts: ArtifactStore | None, access: d.AccessContext, digest: str,
) -> tuple[d.ArtifactRef, object]:
    if artifacts is None or type(digest) is not str or re.fullmatch(_HEX64, digest) is None:
        raise ValueError("Verified CAS readback requires an artifact store and 64-hex SHA-256 digest")
    ref = d.ArtifactRef(digest)
    receipt = artifacts.verify(ref, access)
    if not receipt.verified or receipt.ref != ref:
        raise ValueError("Referenced CAS artifact could not be verified")
    with artifacts.open(ref, None, access) as stream:
        raw = stream.read()
    if sha256(raw).hexdigest() != digest:
        raise ValueError("CAS artifact bytes differed from declared SHA-256")
    return ref, json.loads(raw.decode("utf-8"))


class SchemaReadbackVerifier:
    """Acceptance verifier for SCHEMA_READBACK obligations with optional CAS readback."""

    def __init__(
        self, artifacts: ArtifactStore | None, access: d.AccessContext,
        schemas: Mapping[str, Mapping[str, object]] | None = None,
    ) -> None:
        self._artifacts = artifacts
        self._access = access
        self._lock = RLock()
        self._schemas: dict[str, dict[str, object]] = {
            name: dict(spec) for name, spec in BUILTIN_SCHEMAS.items()
        }
        self._validators: dict[
            str, Callable[[d.Obligation, Mapping[str, object]], d.AcceptanceReceipt | Mapping[str, object] | None]
        ] = {}
        if schemas is not None:
            for name, spec in schemas.items():
                self.register(name, spec)

    def register(self, schema_ref: str, schema: Mapping[str, object]) -> None:
        """Register or update a named JSON Schema definition."""
        if not schema_ref or not isinstance(schema, Mapping):
            raise ValueError("Schema registration requires a nonempty identifier and mapping")
        d.canonical_json(schema)
        with self._lock:
            self._schemas[schema_ref] = dict(schema)

    def register_validator(
        self,
        schema_ref: str,
        validator: Callable[[d.Obligation, Mapping[str, object]], d.AcceptanceReceipt | Mapping[str, object] | None],
    ) -> None:
        """Register an optional deterministic project validator for a named schema_ref."""
        if not schema_ref or not callable(validator):
            raise ValueError("Validator registration requires a nonempty schema_ref and callable")
        with self._lock:
            self._validators[schema_ref] = validator

    def resolve(self, envelope: d.TaskEnvelope) -> Mapping[str, object] | None:
        """Resolve an obligation's output schema by registered ID, inline context, or CAS digest."""
        ref = envelope.output_schema_ref
        with self._lock:
            if ref in self._schemas:
                return self._schemas[ref]
        inline = envelope.context.get("output_schema")
        if isinstance(inline, Mapping):
            return inline
        if ref.startswith("artifact:"):
            _, loaded = _read_verified_json(self._artifacts, self._access, ref.removeprefix("artifact:"))
            if isinstance(loaded, Mapping):
                return loaded
        return None

    def __call__(self, obligation: d.Obligation, payload: d.JSONMap) -> d.AcceptanceReceipt:
        envelope = obligation.envelope
        try:
            schema = self.resolve(envelope)
            if schema is None:
                return d.AcceptanceReceipt(
                    False, reason=f"Output schema {envelope.output_schema_ref!r} is unavailable",
                )
            if not isinstance(payload, Mapping):
                return d.AcceptanceReceipt(False, reason="Acknowledgement payload must be an object")
            target: object = payload
            evidence_ref: str | None = None
            raw_ref = payload.get("artifact_ref")
            if raw_ref is not None:
                digest = raw_ref.get("sha256") if isinstance(raw_ref, Mapping) else raw_ref
                ref, stored = _read_verified_json(self._artifacts, self._access, str(digest))
                if not isinstance(stored, Mapping):
                    return d.AcceptanceReceipt(False, reason="Stored CAS document must be a JSON object")
                if "document" in payload and d.canonical_json(payload["document"]) != d.canonical_json(stored):
                    return d.AcceptanceReceipt(False, reason="Inline payload differs from stored CAS bytes")
                target = stored
                evidence_ref = ref.sha256
            validate_json_schema(target, schema)
            if not isinstance(target, Mapping):
                return d.AcceptanceReceipt(False, reason="Expected a receipt object")
            gate = None
            if envelope.output_schema_ref == "looplab.gate_receipt/v1":
                if not envelope.input_digest or target.get("input_digest") != envelope.input_digest:
                    return d.AcceptanceReceipt(False, reason="Gate does not bind the frozen input")
                expected = envelope.context.get("required_check_ids")
                if not expected:
                    return d.AcceptanceReceipt(False, reason="Frozen gate check IDs are unavailable")
                gate = evaluate_gate_receipt(target, expected)
                if not gate["overall_pass"]:
                    return d.AcceptanceReceipt(
                        False, evidence_ref, reason="Required checks are incomplete or did not pass",
                        payload=gate,
                    )
            if "cycle_id" in envelope.context and target.get("cycle_id") != envelope.context["cycle_id"]:
                return d.AcceptanceReceipt(False, reason="Output does not bind the frozen cycle")
            if "input_digest" in target and target["input_digest"] != envelope.input_digest:
                return d.AcceptanceReceipt(False, reason="Output input_digest does not bind the frozen envelope")
            if "input_digest" in payload and payload["input_digest"] != envelope.input_digest:
                return d.AcceptanceReceipt(False, reason="Payload input_digest does not bind the frozen envelope")
            if envelope.output_schema_ref == "looplab-review/v1":
                raw_review_text = d.canonical_json(target).decode("utf-8", errors="replace")
                if _REVIEW_SECRET_LEAK.search(raw_review_text):
                    return d.AcceptanceReceipt(
                        False, reason="Review output contains forbidden credential or bearer token material",
                    )
                allowed_refs = envelope.context.get("allowed_evidence_refs")
                if isinstance(allowed_refs, (list, tuple)) and allowed_refs:
                    allowed_set = {str(ref) for ref in allowed_refs}
                    for finding in target.get("findings", ()):
                        if isinstance(finding, Mapping):
                            cited = {str(r) for r in finding.get("evidence_refs", ())}
                            if not cited <= allowed_set:
                                return d.AcceptanceReceipt(
                                    False,
                                    reason="Review finding cites evidence_refs outside allowed_evidence_refs",
                                )
            extra_payload: dict[str, object] = {}
            if envelope.output_schema_ref == "looplab.report-card/v1":
                if isinstance(target.get("publication_draft"), Mapping):
                    extra_payload["publication_draft"] = dict(target["publication_draft"])
                if isinstance(target.get("attachments"), (list, tuple)):
                    extra_payload["attachments"] = list(target["attachments"])
                if isinstance(target.get("target"), Mapping) and isinstance(target["target"].get("attachments"), (list, tuple)):
                    extra_payload.setdefault("attachments", list(target["target"]["attachments"]))
            elif envelope.output_schema_ref == "looplab.report-publication/v1":
                v_sum = target.get("validation_summary")
                summary_failed = False
                if isinstance(v_sum, Mapping):
                    ev_val = v_sum.get("errors")
                    ec_val = v_sum.get("errors_count")
                    summary_failed = (
                        (type(ev_val) is int and ev_val > 0)
                        or (isinstance(ev_val, (list, tuple)) and len(ev_val) > 0)
                        or (type(ec_val) is int and ec_val > 0)
                        or v_sum.get("overall_ok") is False
                        or v_sum.get("passed") is False
                        or v_sum.get("ok") is False
                    )
                if target.get("validator_passed") is not True or summary_failed:
                    reason_text = ""
                    if isinstance(target.get("failure_reason"), str) and target["failure_reason"].strip():
                        reason_text = target["failure_reason"].strip()
                    elif (
                        isinstance(v_sum, Mapping)
                        and isinstance(v_sum.get("reason"), str)
                        and v_sum["reason"].strip()
                    ):
                        reason_text = v_sum["reason"].strip()
                    elif summary_failed:
                        reason_text = "Report publication rejected: validation_summary indicates validator failure"
                    else:
                        reason_text = "Report publication rejected: validator_passed must be True (fail-closed)"
                    return d.AcceptanceReceipt(
                        False,
                        evidence_ref,
                        retryable=True,
                        reason=reason_text,
                        payload={
                            "schema_ref": envelope.output_schema_ref,
                            "validator_passed": False,
                            "target_ref": str(target.get("target_ref") or ""),
                            "version": str(target.get("version") or ""),
                            "validation_summary": dict(v_sum) if isinstance(v_sum, Mapping) else {},
                        },
                    )
                covered = target.get("covered_attempt_ids")
                if not isinstance(covered, (list, tuple)):
                    covered = envelope.context.get("pending_attempt_ids", ())
                extra_payload.update({
                    "target_ref": str(target["target_ref"]).strip(),
                    "connector_id": str(
                        target.get("connector_id") or envelope.context.get("connector_id") or "external"
                    ).strip() or "external",
                    "version": str(target["version"]).strip(),
                    "covered_attempt_ids": [str(a).strip() for a in covered if isinstance(a, str) and a.strip()],
                    "validator_passed": True,
                })
                if isinstance(target.get("published_at_utc"), str) and target["published_at_utc"].strip():
                    extra_payload["published_at_utc"] = target["published_at_utc"].strip()
                if isinstance(target.get("evidence_ref"), str) and target["evidence_ref"].strip():
                    extra_payload["evidence_ref"] = target["evidence_ref"].strip()
                if isinstance(target.get("validation_report_ref"), str) and target["validation_report_ref"].strip():
                    extra_payload["validation_report_ref"] = target["validation_report_ref"].strip()
                if isinstance(v_sum, Mapping):
                    extra_payload["validation_summary"] = dict(v_sum)
                if isinstance(target.get("notes"), str) and target["notes"].strip():
                    extra_payload["notes"] = target["notes"].strip()
            with self._lock:
                custom_validator = self._validators.get(envelope.output_schema_ref)
            if custom_validator is not None:
                verdict = custom_validator(obligation, target)
                if isinstance(verdict, d.AcceptanceReceipt):
                    if not verdict.accepted:
                        return verdict
                    extra_payload.update(verdict.payload)
                elif verdict is not None:
                    errors = verdict.get("errors", 0) if isinstance(verdict, Mapping) else 1
                    if type(errors) is not int or errors != 0:
                        reason = str(
                            verdict.get("reason", "Project acceptance validator reported errors")
                        ) if isinstance(verdict, Mapping) else "Project acceptance validator failed"
                        retryable = bool(verdict.get("retryable", False)) if isinstance(verdict, Mapping) else False
                        return d.AcceptanceReceipt(
                            False, evidence_ref, retryable=retryable, reason=reason,
                            payload=dict(verdict) if isinstance(verdict, Mapping) else {},
                        )
                    if isinstance(verdict, Mapping):
                        extra_payload.update(verdict)
            if evidence_ref is None:
                raw_bytes = d.canonical_json(target)
                if self._artifacts is not None:
                    stored_receipt = self._artifacts.put(
                        d.BlobPut(media_type="application/json"), (raw_bytes,), self._access,
                    )
                    if not stored_receipt.verified:
                        return d.AcceptanceReceipt(False, retryable=True, reason="Schema artifact readback failed")
                    evidence_ref = stored_receipt.ref.sha256
                else:
                    evidence_ref = "schema:" + sha256(raw_bytes).hexdigest()
            return d.AcceptanceReceipt(True, evidence_ref, payload={
                "schema_ref": envelope.output_schema_ref, **(gate or {}), **extra_payload,
            })
        except (OSError, TypeError, ValueError, RecursionError) as exc:
            is_rep_pub = envelope.output_schema_ref == "looplab.report-publication/v1"
            return d.AcceptanceReceipt(False, retryable=is_rep_pub, reason=f"Schema validation failed: {exc}")


class WaveManifestVerifier:
    """Acceptance verifier for WAVE_MANIFEST obligations such as research_wave."""

    def __init__(
        self, waves: WorkerPool | None, artifacts: ArtifactStore | None, access: d.AccessContext,
    ) -> None:
        self._waves = waves
        self._artifacts = artifacts
        self._access = access

    def __call__(self, obligation: d.Obligation, payload: d.JSONMap) -> d.AcceptanceReceipt:
        envelope = obligation.envelope
        try:
            validate_json_schema(payload, BUILTIN_SCHEMAS["looplab.research-wave/v1"])
            if "input_digest" in payload and payload["input_digest"] != envelope.input_digest:
                return d.AcceptanceReceipt(False, reason="Wave payload input_digest does not match frozen envelope")
            wave_ref = d.WaveRef(str(payload["wave_id"]))
            observed_manifest: WaveManifest | None = None
            if self._waves is not None:
                try:
                    observed_manifest = self._waves.manifest(wave_ref)
                except KeyError:
                    observed_manifest = None
            cas_manifest: WaveManifest | None = None
            evidence_ref: str | None = None
            if "artifact_ref" in payload:
                ref, stored = _read_verified_json(self._artifacts, self._access, str(payload["artifact_ref"]))
                cas_manifest = decode_value(WaveManifest, stored)
                evidence_ref = ref.sha256
            elif "manifest" in payload:
                cas_manifest = decode_value(WaveManifest, payload["manifest"])
            if observed_manifest is not None and cas_manifest is not None and observed_manifest != cas_manifest:
                return d.AcceptanceReceipt(False, reason="Submitted wave manifest differs from recorded wave state")
            manifest = observed_manifest or cas_manifest
            if manifest is None or manifest.wave != wave_ref:
                return d.AcceptanceReceipt(False, reason="Wave manifest is unavailable or mismatched")
            if manifest.state != "SUCCEEDED" or manifest.quorum < 1 or manifest.min_families < 1:
                return d.AcceptanceReceipt(False, reason="Wave did not reach SUCCEEDED quorum state")
            slots = [member.slot for member in manifest.members]
            if len(set(slots)) != len(slots):
                return d.AcceptanceReceipt(False, reason="Wave manifest contains duplicate member slots")
            succeeded = tuple(
                member for member in manifest.members
                if member.observation.state == "SUCCEEDED"
                and bool(member.observation.evidence_ref)
                and bool(member.observation.output)
            )
            families = {member.family for member in succeeded if member.family}
            if len(succeeded) < manifest.quorum or len(families) < manifest.min_families:
                return d.AcceptanceReceipt(False, reason="Wave manifest lacks verified quorum or provider diversity")
            if evidence_ref is None:
                raw_bytes = d.canonical_json(manifest)
                if self._artifacts is not None:
                    put_receipt = self._artifacts.put(
                        d.BlobPut(media_type="application/json"), (raw_bytes,), self._access,
                    )
                    if not put_receipt.verified:
                        return d.AcceptanceReceipt(False, retryable=True, reason="Wave manifest CAS write failed")
                    evidence_ref = put_receipt.ref.sha256
                else:
                    evidence_ref = manifest.ref
            return d.AcceptanceReceipt(
                True, evidence_ref,
                payload={"wave_id": wave_ref.wave_id, "accepted_slots": len(succeeded), "families": sorted(families)},
            )
        except (OSError, TypeError, ValueError, RecursionError) as exc:
            return d.AcceptanceReceipt(False, reason=f"Wave manifest verification failed: {exc}")


__all__ = [
    "BUILTIN_SCHEMAS",
    "evaluate_gate_receipt",
    "SchemaReadbackVerifier",
    "WaveManifestVerifier",
    "validate_json_schema",
]
