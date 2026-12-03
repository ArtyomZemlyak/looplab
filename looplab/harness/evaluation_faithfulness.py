"""Semantic evidence over the existing task snapshot and protocol amendment history."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, AfterValidator, model_validator

from looplab.core.evaluator_identity import EVALUATOR_DIGEST_RE
from looplab.core.jsonutil import canonical_json_digest
from looplab.core.redact import redact_persisted_text
from looplab.engine.shared import run_dir_evaluator_digest
from looplab.events.invalidation import node_evidence

KIND = "evaluation_contract"


def _safe_text(value: str) -> str:
    if redact_persisted_text(value, max_chars=2000, entropy=False, single_line=True) != value:
        raise ValueError("use single-line text without secrets")
    return value


Text = Annotated[str, Field(min_length=1, max_length=2000), AfterValidator(_safe_text)]
Digest = Annotated[str, Field(pattern=EVALUATOR_DIGEST_RE.pattern)]
_MEANING = ("question", "intended_decision", "target", "label", "cohort", "split",
            "primary_metric", "metric_role", "direction", "scoring_policy", "features",
            "comparability_facets")
_DIGESTS = ("scorer_sha256", "source_sha256", "data_sha256")


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, str_strip_whitespace=True)


class EvaluationContract(_Record):
    """The author's scientific declaration, with explicit room for unknown provenance."""

    proposer: Text
    question: Text | None = None
    intended_decision: Text | None = None
    target: Text | None = None
    label: Text | None = None
    cohort: Text | None = None
    split: Text | None = None
    primary_metric: Text | None = None
    metric_role: Text | None = None
    direction: Literal["min", "max"] | None = None
    scoring_policy: Text | None = None
    features: Annotated[dict[Text, bool | None], Field(max_length=128)] | None = None
    comparability_facets: Annotated[dict[Text, Text], Field(max_length=32)] | None = None
    scorer_sha256: Digest | None = None
    source_sha256: Digest | None = None
    data_sha256: Digest | None = None
    scientific_not_applicable: bool = False


class _Declaration(_Record):
    action: Literal["declare"]
    expected_version: Annotated[int, Field(ge=0)]
    contract: EvaluationContract


class _VectorBinding(_Record):
    upload_id: Text
    source_sha256: Digest
    test_id: Text
    metric: Text
    node_id: Annotated[int, Field(ge=0)]
    attempt: Annotated[int, Field(ge=0)]


class _Review(_Record):
    action: Literal["review"]
    contract_digest: Digest
    reviewer: Text
    inspected_original_first: Literal[True]
    verdict: Literal["agrees", "disagrees", "unknown"]
    reason: Text
    evidence_ref: Text
    observed_digests: Annotated[dict[Literal["scorer_sha256", "source_sha256", "data_sha256"],
                                       Digest], Field(max_length=3)] = Field(default_factory=dict)
    vector_bindings: Annotated[list[_VectorBinding], Field(max_length=128)] = Field(default_factory=list)

    @model_validator(mode="after")
    def _checked_order(self):
        if self.inspected_original_first is not True:
            raise ValueError("review requires inspecting the original question and evaluator first")
        return self


class _Attestation(_Record):
    action: Literal["attest"]
    contract_digest: Digest
    review_id: Text
    reason: Text


_ACTIONS = {"declare": _Declaration, "review": _Review, "attest": _Attestation}


def contract_rows(rows: list[dict], run_uid: str) -> list[dict]:
    return [r for r in rows if r.get("kind") == KIND and r.get("run_uid") == run_uid]


def valid_journal_payload(row: dict) -> bool:
    payload = row.get("payload")
    if not isinstance(payload, dict) or type(row.get("at_event_seq")) is not int:
        return False
    action = payload.get("action")
    if action == "declare":
        packet = payload.get("packet")
        if (not isinstance(packet, dict) or type(packet.get("version")) is not int
                or packet["version"] < 1 or payload.get("contract_digest") is None
                or "evaluator_digest" not in packet
                or canonical_json_digest(packet) != payload["contract_digest"]):
            return False
        try:
            EvaluationContract.model_validate(packet.get("contract"))
        except ValidationError:
            return False
        return True
    if action not in ("review", "attest") or row.get("author") != {
            "kind": "operator", "credential": "owner"}:
        return False
    try:
        _ACTIONS[action].model_validate(payload)
    except ValidationError:
        return False
    return True


def prepare_record(rd: Path, raw: dict, rows: list[dict], state, *, agent_token: bool) -> dict:
    """Prepare a journal payload under the existing amendment lock."""
    action = raw.get("action")
    model = _ACTIONS.get(action) if isinstance(action, str) else None
    if model is None:
        raise ValueError("evaluation_contract action must be declare, review or attest")
    try:
        request = model.model_validate(raw)
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, e["loc"])) for e in exc.errors()[:8])
        raise ValueError(f"invalid evaluation_contract fields: {fields}") from None
    history = contract_rows(rows, state.run_uid)
    declarations = [r for r in history if r["payload"]["action"] == "declare"]
    latest = declarations[-1]["payload"] if declarations else None
    if isinstance(request, _Declaration):
        version = latest["packet"]["version"] if latest else 0
        if request.expected_version != version:
            raise Conflict("evaluation contract version changed")
        snapshot = json.loads((rd / "task.snapshot.json").read_bytes())
        packet = {
            "version": version + 1,
            "original_question": redact_persisted_text(state.goal, max_chars=2000, entropy=True),
            "task_snapshot_sha256": canonical_json_digest(snapshot),
            "evaluator_digest": run_dir_evaluator_digest(rd, run_uid=state.run_uid) or None,
            "contract": request.contract.model_dump(),
        }
        return {"action": action, "packet": packet, "contract_digest": canonical_json_digest(packet)}
    if agent_token:
        raise PermissionError("only the owner can record independent review or operator attestation")
    declaration = next((r["payload"] for r in declarations
                        if r["payload"]["contract_digest"] == request.contract_digest), None)
    if declaration is None:
        raise Conflict("evaluation contract digest is unavailable")
    if isinstance(request, _Review):
        proposer = declaration["packet"]["contract"]["proposer"]
        if request.reviewer.casefold() == proposer.casefold():
            raise ValueError("the reviewer must be independent of the proposer")
    else:
        review = _latest_review(history, request.contract_digest)
        if (review is None or review["amendment_id"] != request.review_id
                or review["payload"]["verdict"] != "agrees"):
            raise Conflict("operator attestation requires the current agreeing independent review")
    return request.model_dump()


class Conflict(ValueError):
    """Stale or unavailable protocol evidence."""


def _latest_review(history: list[dict], digest: str) -> dict | None:
    return next((r for r in reversed(history) if r["payload"]["action"] == "review"
                 and r["payload"]["contract_digest"] == digest), None)


def verify(contract: EvaluationContract, *, job_role: str | None,
           execution_integrity_verified: bool | None, expected_direction: str | None,
           review: dict | None = None, attestation: dict | None = None) -> dict:
    """Return a verdict with separate machine, reviewer, and operator evidence tiers."""
    unavailable_features = sorted(name for name, available in (contract.features or {}).items()
                                  if available is False)
    missing = [name for name in (*_MEANING, *_DIGESTS) if getattr(contract, name) is None]
    if any(available is None for available in (contract.features or {}).values()):
        missing.append("feature availability")
    machine = {"execution_integrity_verified": execution_integrity_verified,
               "unavailable_features": unavailable_features, "missing": missing}
    if contract.scientific_not_applicable and job_role == "recovery":
        return {"status": "unknown", "reason": "scientific_not_applicable", "applicable": False,
                "machine_validation": {"status": "not_applicable"},
                "independent_review": None, "operator_attestation": None}
    if contract.scientific_not_applicable:
        machine.update(status="rejected", reason="scientific opt-out requires job_role=recovery")
    elif unavailable_features:
        machine.update(status="rejected", reason="features unavailable at inference")
    elif contract.direction and expected_direction and contract.direction != expected_direction:
        machine.update(status="rejected", reason="metric direction differs from the task")
    elif execution_integrity_verified is False:
        machine.update(status="rejected", reason="evaluator identity differs")
    elif missing or execution_integrity_verified is not True:
        machine.update(status="unknown", reason="incomplete machine evidence")
    else:
        machine.update(status="verified", reason="required fields and evaluator binding verified")
    observed = review["payload"] if review else {}
    mismatches = [name for name in _DIGESTS if name in observed.get("observed_digests", {})
                  and getattr(contract, name) is not None
                  and observed["observed_digests"][name] != getattr(contract, name)]
    if machine["status"] == "rejected":
        status, reason = "rejected", machine["reason"]
    elif observed.get("verdict") == "disagrees" or mismatches:
        status, reason = "rejected", "independent semantic review disagrees"
    elif machine["status"] != "verified":
        status, reason = "unknown", machine["reason"]
    elif observed.get("verdict") != "agrees" or any(
            name not in observed.get("observed_digests", {}) for name in _DIGESTS):
        status, reason = "unknown", "complete independent semantic review required"
    elif not attestation or attestation["payload"]["review_id"] != review["amendment_id"]:
        status, reason = "unknown", "operator attestation of the current review required"
    else:
        status, reason = "attested", "machine, independent review, and operator evidence recorded"
    return {"status": status, "reason": reason, "applicable": True, "machine_validation": machine,
            "independent_review": review, "operator_attestation": attestation,
            "mismatched_review_digests": mismatches}


def protocol_comparison(rows: list[dict], run_uid: str | None, low: int, high: int) -> dict:
    """The conservative protocol flag and granular journal evidence between two versions."""
    intervening = [r for r in rows if r.get("run_uid") == run_uid and low < r["version"] <= high]
    changed = []
    for row in intervening:
        payload = row.get("payload") or {}
        if row["kind"] == "task":
            facets = [f"task.{name}" for name, value in (payload.get("changes") or {}).items() if value]
        elif row["kind"] == "files":
            facets = [f"files:{f['path']}" for f in (payload.get("files") or []) if f.get("path")]
        else:
            continue
        changed.append({"amendment_id": row["amendment_id"], "version": row["version"],
                        "facets": sorted(facets) or [row["kind"]]})
    complete = len({r["version"] for r in intervening}) == len(intervening) == high - low
    return {"same_protocol": False if changed else True if complete else None,
            "changed_facets": changed}


def node_verdict(rows: list[dict], state, node, *, complete: bool) -> dict:
    """Resolve the contract that existed when this node was registered."""
    unknown = {"status": "unknown", "applicable": True, "contract_digest": None}
    if not complete:
        return {**unknown, "reason": "protocol history incomplete"}
    version = getattr(node, "protocol_version", None)
    seq = getattr(node, "terminal_event_seq", None)
    if version is None or seq is None or node_evidence(node.id, node.attempt) in state.invalidated_evidence:
        return {**unknown, "reason": "current terminal node or protocol version unavailable"}
    history = contract_rows(rows, state.run_uid)
    row = next((r for r in reversed(history) if r["payload"]["action"] == "declare"
                and r["version"] <= version and r["at_event_seq"] < seq), None)
    if row is None:
        return {**unknown, "reason": "no evaluation contract recorded for the node"}
    payload = row["payload"]
    packet, digest = payload["packet"], payload["contract_digest"]
    contract = EvaluationContract.model_validate(packet["contract"])
    expected = packet["evaluator_digest"]
    pinned = node.expected_evaluator_digest
    integrity = pinned == expected if pinned and expected and node.status == "evaluated" else None
    prior = [r for r in rows if r.get("run_uid") == state.run_uid and r.get("at_event_seq", seq) < seq]
    protocol = protocol_comparison(prior, state.run_uid, row["version"],
                                   max(version, max((r["version"] for r in prior), default=0)))
    if protocol["same_protocol"] is not True:
        integrity = None
    review = _latest_review(history, digest)
    attestation = next((r for r in reversed(history) if r["payload"]["action"] == "attest"
                        and r["payload"]["contract_digest"] == digest), None)
    result = verify(contract, job_role=node.job_role, execution_integrity_verified=integrity,
                    expected_direction=state.direction, review=review, attestation=attestation)
    return {**result, "contract_digest": digest, "contract_version": packet["version"],
            "node_id": node.id, "attempt": node.attempt, "terminal_seq": seq,
            "protocol": protocol, "evaluator_digest": expected, "node_evaluator_pin": pinned,
            "facets": {k: getattr(contract, k) for k in (*_MEANING, *_DIGESTS)}}


def compare(left: dict, right: dict) -> dict:
    """Require semantic evidence on both sides before a scientific comparison."""
    a, b = left.get("facets", {}), right.get("facets", {})
    changed = [key for key, value in a.items()
               if value is not None and b.get(key) is not None and value != b[key]]
    if changed or "rejected" in (left["status"], right["status"]):
        status, reason = "rejected", "scientific facets differ or were rejected"
    elif left["status"] == right["status"] == "attested":
        status, reason = "attested", "both contracts attest matching scientific facets"
    else:
        status, reason = "unknown", "scientific comparability requires two attested contracts"
    return {"status": status, "reason": reason, "changed_facets": changed,
            "contract_digests": [left.get("contract_digest"), right.get("contract_digest")]}


def vector_verdict(result: dict, upload: dict, metric: str) -> dict:
    """Bind the reviewer to exact saved vectors independently of scalar consistency."""
    origin = upload.get("source") or {}
    binding = {"upload_id": upload.get("upload_id"), "source_sha256": origin.get("sha256"),
               "test_id": upload.get("test_id"), "metric": metric,
               "node_id": upload.get("node_id"), "attempt": upload.get("node_generation")}
    receipt = (result.get("independent_review") or {}).get("payload") or {}
    current = (not upload.get("stale") and binding["node_id"] == result.get("node_id")
               and type(binding["attempt"]) is int and binding["attempt"] == result.get("attempt")
               and type(upload.get("node_terminal_seq")) is int
               and upload["node_terminal_seq"] == result.get("terminal_seq"))
    if not current:
        status, reason = "unknown", "saved-vector attempt binding unavailable"
    elif ((check := upload.get("consistency") or {}).get("metric") == metric
          and check.get("status") == "differs_from_measured"):
        status, reason = "rejected", "saved vector disagrees with its declared scalar"
    elif result["status"] != "attested":
        status, reason = result["status"], result["reason"]
    elif binding not in receipt.get("vector_bindings", ()):
        status, reason = "unknown", "independent review of this saved vector required"
    else:
        status, reason = "attested", "review and operator attestation cover this saved vector"
    return {"status": status, "reason": reason, "binding": binding,
            "contract_digest": result.get("contract_digest"), "facets": result.get("facets", {})}


def external_contract_sidecar(path: Path) -> Path:
    """Sidecar path storing a bound external EvaluationContract without matching `*.json` globs."""
    return Path(path).with_suffix(".contract")


def bind_external_contract(*, attempt_id: Text, origin: Literal["wrap", "ingest"],
                           attempt_sha256: str, contract: EvaluationContract) -> dict:
    """Bind the declaration to the exact external receipt or imported attempt bytes."""
    from pydantic import TypeAdapter

    packet = {
        "attempt_id": TypeAdapter(Text).validate_python(attempt_id, strict=True),
        "origin": TypeAdapter(Literal["wrap", "ingest"]).validate_python(origin),
        "attempt_sha256": TypeAdapter(Digest).validate_python(attempt_sha256, strict=True),
        "contract": contract.model_dump(),
    }
    return {**packet, "contract_digest": canonical_json_digest(packet)}


def external_verdict(binding: dict, *, attempt_id: str, attempt_sha256: str,
                     observed_digests: dict, job_role: str | None = None,
                     expected_direction: str | None = None,
                     review: dict | None = None, attestation: dict | None = None) -> dict:
    """Resolve external evidence without requiring a native node or journal.

    Optional review and attestation rows must come from the caller's trusted
    operator store. A valid attempt binding supplies machine evidence only.
    """
    refusal = {"status": "rejected", "attempt_id": attempt_id, "contract_digest": None}
    try:
        contract = EvaluationContract.model_validate(binding["contract"])
        expected = bind_external_contract(
            attempt_id=binding["attempt_id"], origin=binding["origin"],
            attempt_sha256=binding["attempt_sha256"], contract=contract,
        )
    except (KeyError, TypeError, ValidationError):
        return {**refusal, "reason": "external contract binding is malformed"}
    digest = expected["contract_digest"]
    identity_matches = (binding == expected and attempt_id == binding["attempt_id"]
                        and attempt_sha256 == binding["attempt_sha256"])
    matches = [observed_digests.get(name) == getattr(contract, name)
               for name in _DIGESTS if observed_digests.get(name) is not None
               and getattr(contract, name) is not None]
    integrity = (False if not identity_matches or False in matches else
                 True if len(matches) == len(_DIGESTS) else None)
    if review is not None or attestation is not None:
        try:
            reviewed = _Review.model_validate((review or {})["payload"])
            review_id = review["amendment_id"]
            if (not isinstance(review_id, str) or not review_id
                    or reviewed.contract_digest != digest
                    or reviewed.reviewer.casefold() == contract.proposer.casefold()):
                raise ValueError("review does not match the external contract")
            if attestation is not None and _Attestation.model_validate(
                    attestation["payload"]).contract_digest != digest:
                raise ValueError("attestation does not match the external contract")
        except (KeyError, TypeError, ValueError):
            return {**refusal, "reason": "external review or attestation binding differs"}
    verdict = verify(contract, job_role=job_role, expected_direction=expected_direction,
                     execution_integrity_verified=integrity, review=review, attestation=attestation)
    return {**verdict, "attempt_id": attempt_id, "contract_digest": digest,
            "facets": {name: getattr(contract, name) for name in (*_MEANING, *_DIGESTS)}}


def external_receipt_verdict(path: Path, binding: dict, *, observed_digests: dict,
                             expected_direction: str | None = None,
                             review: dict | None = None, attestation: dict | None = None) -> dict:
    """Check a saved wrap or ingest receipt without creating a native Node."""
    import hashlib

    from looplab.core.jsonutil import strict_json_loads
    from looplab.core.node_evidence import read_bounded_regular_file

    limit = 2 * 1024 * 1024
    raw = read_bounded_regular_file(path, limit + 1)
    if raw is None or len(raw) > limit:
        return {"status": "unknown", "reason": "external attempt receipt unavailable"}
    try:
        row = strict_json_loads(raw)
    except (ValueError, RecursionError):
        return {"status": "unknown", "reason": "external attempt receipt unreadable"}
    if not isinstance(row, dict):
        return {"status": "unknown", "reason": "invalid external attempt receipt"}
    if path.parent.name == "attempts" and row.get("trust") == "external_observed":
        origin, attempt_id = "wrap", f"wrap:{row.get('name', path.parent.parent.name)}:{path.stem}"
    elif path.parent.name == "imported-attempts" and row.get("mode") == "imported":
        origin, attempt_id = "ingest", f"import:{row.get('attempt_id')}"
    else:
        return {"status": "unknown", "reason": "external attempt receipt origin unavailable"}
    if not isinstance(binding, dict):
        return {"status": "rejected", "reason": "external contract binding is malformed"}
    if binding.get("origin") != origin:
        return {"status": "rejected", "reason": "external attempt origin differs"}
    if row.get("status") != "succeeded" or type(row.get("exit_code")) is not int or row["exit_code"] != 0:
        return {"status": "unknown", "reason": "external attempt did not produce successful evidence"}
    return external_verdict(binding, attempt_id=attempt_id, attempt_sha256=hashlib.sha256(raw).hexdigest(),
                            observed_digests=observed_digests, job_role=row.get("job_role"),
                            expected_direction=expected_direction, review=review, attestation=attestation)
