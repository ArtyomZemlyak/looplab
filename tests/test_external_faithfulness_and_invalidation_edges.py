from concurrent.futures import ThreadPoolExecutor
from graphlib import CycleError

import pytest

from looplab.harness.evaluation_faithfulness import (
    EvaluationContract, bind_external_contract, compare, external_verdict,
)
from looplab.harness.evidence_edges import EvidenceEdges, EvidenceRevisionConflict, KINDS, REPAIR_STEPS


def _verdict(origin, *, attest=False, **changes):
    digests = {name: "a" * 64 for name in ("source_sha256", "scorer_sha256", "data_sha256")}
    fields = dict(proposer="author", question="Question", intended_decision="Select a candidate",
                  target="target", label="label", cohort="cohort", split="test",
                  primary_metric="score", metric_role="primary", direction="max",
                  scoring_policy="policy", features={"available": True},
                  comparability_facets={"window": "fixed"}, **digests)
    contract = EvaluationContract(**(fields | changes))
    binding = bind_external_contract(attempt_id=origin, origin=origin,
                                     attempt_sha256="b" * 64, contract=contract)
    review = attestation = None
    if attest:
        review = {"amendment_id": "review-id", "payload": {
            "action": "review", "contract_digest": binding["contract_digest"], "reviewer": "reviewer",
            "inspected_original_first": True, "verdict": "agrees", "reason": "inputs match",
            "evidence_ref": "readback", "observed_digests": digests,
        }}
        attestation = {"payload": {"action": "attest", "contract_digest": binding["contract_digest"],
                                   "review_id": "review-id", "reason": "confirmed"}}
    return external_verdict(binding, attempt_id=origin, attempt_sha256="b" * 64,
                            observed_digests=digests, review=review, attestation=attestation)


@pytest.mark.parametrize("changes,facet", [
    ({"target": "other"}, "target"), ({"cohort": "other"}, "cohort"),
    ({"split": "other"}, "split"), ({"features": {"unavailable": False}}, "features"),
])
def test_external_comparison_requires_matching_facets(changes, facet):
    left = _verdict("wrap")
    assert left["machine_validation"]["status"] == "verified"
    assert left["status"] == "unknown"
    verdict = compare(left, _verdict("ingest", **changes))
    assert verdict["status"] == "rejected"
    assert facet in verdict["changed_facets"]


def test_matching_external_contracts_can_be_attested():
    assert compare(_verdict("wrap", attest=True), _verdict("ingest", attest=True))["status"] == "attested"


def test_external_binding_rejects_replaced_attempt():
    binding = bind_external_contract(attempt_id="one", origin="wrap", attempt_sha256="a" * 64,
                                     contract=EvaluationContract(proposer="owner"))
    assert external_verdict(binding, attempt_id="one", attempt_sha256="b" * 64,
                            observed_digests={})["status"] == "rejected"


def test_online_withdrawal_and_independent_repairs(tmp_path):
    path = tmp_path / "evidence.db"
    graph = EvidenceEdges(path)
    kinds, edges = {}, {}
    for arm in ("one", "two"):
        ids = [f"{arm}:{kind}" for kind in KINDS]
        kinds.update(zip(ids, KINDS))
        edges.update({child: [parent] for parent, child in zip(ids, ids[1:])})
    assert graph.register(kinds, edges, expected_revision=0) == 1
    with pytest.raises(CycleError):
        graph.register({}, {"one:attempt": ["one:external_page_version"]}, expected_revision=1)
    with pytest.raises(EvidenceRevisionConflict):
        graph.revoke("one:predictions", "wrong scoring config", expected_revision=0)
    revision = graph.revoke("one:predictions", "wrong scoring config", expected_revision=1)
    reopened = EvidenceEdges(path)
    state = reopened.snapshot(expected_revision=revision)
    assert state["status"] == {
        "one:predictions": "INVALIDATED",
        **{f"one:{kind}": "STALE" for kind in KINDS[3:]},
    }
    for i, step in enumerate(sorted(REPAIR_STEPS - {"docs_synced"}), 1):
        revision = reopened.record_repair("one:predictions", step, f"{i:064x}",
                                         expected_revision=revision)
    assert reopened.snapshot()["open_caveats"]["one:external_page_version"] == "STALE"
    with pytest.raises(ValueError, match="own receipt"):
        reopened.record_repair("one:predictions", "docs_synced", f"{1:064x}", expected_revision=revision)
    reopened.record_repair("one:predictions", "docs_synced", "a" * 64, expected_revision=revision)
    after = reopened.snapshot()
    assert after["open_caveats"] == {}
    assert after["status"] == state["status"]


def test_revision_serializes_concurrent_writers(tmp_path):
    graph = EvidenceEdges(tmp_path / "evidence.db")

    def register(subject):
        try:
            return graph.register({subject: "attempt"}, {}, expected_revision=0)
        except EvidenceRevisionConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert set(pool.map(register, ("one", "two"))) == {1, None}
    assert len(graph.snapshot()["kinds"]) == 1


@pytest.mark.parametrize("origin", ["wrap", "ingest"])
def test_verify_saved_external_receipt(tmp_path, origin):
    import hashlib
    import json

    from looplab.harness.evaluation_faithfulness import external_receipt_verdict

    row = {"status": "succeeded", "exit_code": 0}
    if origin == "wrap":
        path = tmp_path / "attempts" / "key.json"
        identity = "wrap:scope:key"
        row.update(trust="external_observed", name="scope")
    else:
        path = tmp_path / "imported-attempts" / "key.json"
        identity = "import:imported"
        row.update(mode="imported", attempt_id="imported")
    path.parent.mkdir()
    raw = json.dumps(row).encode()
    path.write_bytes(raw)
    binding = bind_external_contract(attempt_id=identity, origin=origin,
                                     attempt_sha256=hashlib.sha256(raw).hexdigest(),
                                     contract=EvaluationContract(proposer="owner", target="target"))
    result = external_receipt_verdict(path, binding, observed_digests={})
    assert result["status"] == "unknown"
    assert result["attempt_id"] == identity
    path.write_bytes(raw + b"\n")
    assert external_receipt_verdict(path, binding, observed_digests={})["status"] == "rejected"
