import copy
import hashlib
import hmac
import json
from io import BytesIO

import pytest
from PIL import Image

from looplab.core.gate_contract import canonical_digest
from looplab.harness.evidence_edges import EvidenceEdges, EvidenceRevisionConflict
from looplab.harness.report_bindings import bind_report_facts
from looplab.harness.report_facts import FactCell, FactManifest
from looplab.harness.rulepacks import RulepackValidationError, verify_reporting_v32_receipt

KEY = b"fixture-validator-key"
BODY = b"rendered report"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def facts(tmp_path):
    fields = dict(metric="recall", slice="all", units="%", control="control",
                  estimate=42.25, ci=(41, 43), holm_family="primary")
    artifact = json.dumps({"result/1": fields}).encode()
    cell = FactCell(cell_id="cell", attempt_id="stable-attempt", artifact_sha256=sha(artifact),
                    json_pointer="/result~11", role="blocking", status="MEASURED", **fields)
    evidence = EvidenceEdges(tmp_path / "facts.db")
    revision = evidence.register({"stable-attempt": "attempt", "cell": "report_cell"},
                                 {"cell": ["stable-attempt"]}, expected_revision=0)
    return cell, artifact, evidence, revision


def test_native_and_imported_fact_manifests_are_identical(facts, tmp_path):
    cell, artifact, evidence, revision = facts
    path = tmp_path / "facts.json"
    native = {"stable-attempt": artifact}
    imported = {sha(artifact): artifact}
    unknown = FactCell(cell_id="other", metric="score", slice="all", units="pp",
                       role="info", status="UNKNOWN")
    one = bind_report_facts([unknown, cell], evidence=evidence, evidence_revision=revision,
                            read_artifact=lambda attempt, _: native[attempt], destination=path)
    two = bind_report_facts([cell, unknown], evidence=evidence, evidence_revision=revision,
                            read_artifact=lambda _, digest: imported[digest])
    assert one.sha256 == two.sha256
    assert FactManifest.model_validate_json(path.read_bytes()) == one

    with pytest.raises(ValueError, match="artifact fact differs"):
        bind_report_facts([cell.model_copy(update={"units": "pp"})], evidence=evidence,
                          evidence_revision=revision, read_artifact=lambda *_: artifact)
    evidence.revoke("stable-attempt", "known bias", expected_revision=revision)
    with pytest.raises(EvidenceRevisionConflict):
        bind_report_facts([cell], evidence=evidence, evidence_revision=revision,
                          read_artifact=lambda *_: artifact, destination=path)
    with pytest.raises(ValueError, match="stale"):
        bind_report_facts([cell], evidence=evidence, evidence_revision=revision + 1,
                          read_artifact=lambda *_: artifact, destination=path)
    assert FactManifest.model_validate_json(path.read_bytes()) == one


def _png(dpi):
    stream = BytesIO()
    Image.new("RGB", (4, 4)).save(stream, format="PNG", dpi=(dpi, dpi))
    return stream.getvalue()


def _signed(receipt):
    receipt = {key: value for key, value in receipt.items() if key != "signature"}
    signature = hmac.new(KEY, canonical_digest(receipt).encode("ascii"), hashlib.sha256).hexdigest()
    return {**receipt, "signature": signature}


@pytest.mark.parametrize("defect", [
    None, "estimate", "units", "separate_problem_hypotheses_what_changed",
    "embedded_confirmations", "proven_problems", "no_bare_hashes_in_main_layer",
    "complete_numeric_coverage", "corrupt", "low_dpi", "missing_diagram", "signature",
    "body", "revision",
])
def test_receipt_checks_exact_facts_structure_and_diagram(facts, defect):
    cell, artifact, evidence, revision = facts
    manifest = bind_report_facts([cell], evidence=evidence, evidence_revision=revision,
                                 read_artifact=lambda *_: artifact)
    raw = _png(72 if defect == "low_dpi" else 300)
    if defect == "corrupt":
        raw = raw[:40]
    diagrams = {} if defect == "missing_diagram" else {"diagram": raw}
    checks = dict.fromkeys((
        "separate_problem_hypotheses_what_changed", "embedded_confirmations",
        "proven_problems", "complete_numeric_coverage", "no_bare_hashes_in_main_layer",
    ), True)
    readings = copy.deepcopy(manifest.readings())
    if defect in checks:
        checks[defect] = False
    if defect == "estimate":
        readings["cell"]["estimate"] += 0.01
    if defect == "units":
        readings["cell"]["units"] = "pp"
    receipt = _signed(dict(
        signer="validator", profile="3.2", fact_manifest_sha256=manifest.sha256,
        evidence_revision=revision + int(defect == "revision"), body_sha256=sha(BODY),
        changes_architecture=True, checks=checks, readings=readings,
        diagrams={name: sha(data) for name, data in diagrams.items()},
    ))
    if defect == "signature":
        receipt["checks"]["extra"] = True
    args = dict(manifest=manifest, rendered_body=BODY + b"!" if defect == "body" else BODY,
                trusted_keys={"validator": KEY}, diagram_bytes=diagrams, changes_architecture=True)
    if defect is None:
        assert verify_reporting_v32_receipt(receipt, **args)["fact_manifest_sha256"] == manifest.sha256
    else:
        with pytest.raises(RulepackValidationError):
            verify_reporting_v32_receipt(receipt, **args)


def test_research_export_fences_opt_in_manifest(facts, tmp_path):
    from fastapi import HTTPException

    from looplab.events.eventstore import EventStore
    from looplab.events.run_generation import run_generation_token
    from looplab.harness.research_export import export

    cell, artifact, evidence, revision = facts
    rd = tmp_path / "run"
    rd.mkdir()
    store = EventStore(rd / "events.jsonl")
    store.append("run_started", {"run_id": "run", "run_uid": "u", "task_id": "t",
                                 "direction": "max", "goal": "Measure recall"})
    report = store.append("report_generated", {"content": {"headline": "Result"}})
    generation = run_generation_token(store.read_all())
    manifest = bind_report_facts([cell], evidence=evidence, evidence_revision=revision,
                                 read_artifact=lambda *_: artifact)
    args = dict(fact_manifest=manifest, evidence=evidence)
    assert export(rd, generation, [report.seq], **args)["fact_manifest_sha256"] == manifest.sha256
    evidence.revoke("stable-attempt", "known bias", expected_revision=revision)
    with pytest.raises(HTTPException, match="revision changed"):
        export(rd, generation, [report.seq], **args)
