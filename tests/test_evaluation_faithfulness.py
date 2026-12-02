"""CPU acceptance for the evaluation faithfulness audit and native evidence joins."""
from __future__ import annotations

import hashlib

import pytest

from looplab.events.replay import fold
from looplab.harness.campaign import read_journal
from looplab.harness.evaluation_faithfulness import (
    EvaluationContract, compare, node_verdict, protocol_comparison, verify,
)
from test_campaign_protocol import (
    AGENT, OWNER, _amend, _arrays, _client, _experiment, _gen, _make_run, _repo, _upload,
)

SCORER = "print('{\"recall\": 0.5}')\n"
DIGESTS = {"scorer_sha256": hashlib.sha256(SCORER.encode()).hexdigest(),
           "source_sha256": "a" * 64, "data_sha256": "b" * 64}


def _contract(**changes):
    return EvaluationContract(
        proposer="experiment author", question="Can we predict the immediate next event?",
        intended_decision="Select a forecasting model", target="immediate_next_event",
        label="first observed event", cohort="all active accounts", split="time-held-out",
        primary_metric="FUR@200", metric_role="selection", direction="max",
        scoring_policy="one prediction per query", features={"historical_profile": True},
        comparability_facets={"aggregation": "mean"}, **DIGESTS,
    ).model_copy(update=changes)


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    root, client = _client(tmp_path, monkeypatch)
    repo = _repo(tmp_path)
    (repo / "score.py").write_bytes(SCORER.encode())
    rd, store = _make_run(root, "camp", repo, nodes=())
    return client, repo, rd, store


def _record(campaign, action_id, *, headers=OWNER, **payload):
    client, _, _, store = campaign
    return _amend(client, "camp", store, "evaluation_contract", action=action_id,
                  headers=headers, evaluation_contract=payload)


def _saved(response):
    assert response.status_code == 200, response.text
    return response.json()["amendment"]


def _declare(campaign, version=0, **changes):
    return _saved(_record(campaign, f"declare-{version}", headers=AGENT, action="declare",
                          expected_version=version, contract=_contract(**changes).model_dump()))


def _node(campaign, node_id, declaration, *, finish=True, role="score", artifact=False):
    _, _, rd, store = campaign
    version = len(read_journal(rd)[0])
    packet = declaration["payload"]["packet"]
    store.append("node_created", {"node_id": node_id, "operator": "score", "parent_ids": [],
                                 "idea": {"operator": "score"}, "job_role": role,
                                 "protocol_version": version,
                                 "expected_evaluator_digest": packet["evaluator_digest"],
                                 **({"node_kind": "artifact"} if artifact else {})})
    if finish:
        store.append("node_evaluated", {"node_id": node_id, "metric": None if artifact else .5,
                                       "extra_metrics": {} if artifact else {"FUR@200": .5}})


def _review_body(declaration, **changes):
    return {"action": "review", "contract_digest": declaration["payload"]["contract_digest"],
            "reviewer": "independent evaluator", "inspected_original_first": True,
            "reason": "Checked the original question, evaluator and data lineage",
            "evidence_ref": "review memo 1", "verdict": "agrees",
            "observed_digests": DIGESTS, **changes}


def _attest(campaign, declaration, review):
    return _saved(_record(campaign, "attest-" + review["amendment_id"], action="attest",
                          review_id=review["amendment_id"], reason="Operator reviewed evidence",
                          contract_digest=declaration["payload"]["contract_digest"]))


def _verdict(campaign, node_id):
    _, _, rd, store = campaign
    state = fold(store.read_all())
    rows, health = read_journal(rd)
    return node_verdict(rows, state, state.nodes[node_id], complete=health["read_complete"])


@pytest.mark.parametrize(("facet", "changed"), [
    ("target", "next_converted_event"), ("label", "converted event only"),
    ("cohort", "returning accounts only"), ("split", "random holdout"),
    ("scoring_policy", "best of two predictions"),
])
def test_equal_values_on_changed_scientific_facets_are_not_comparable(campaign, facet, changed):
    first = _declare(campaign)
    _node(campaign, 0, first)
    review = _saved(_record(campaign, "review-first", **_review_body(first)))
    _attest(campaign, first, review)
    second = _declare(campaign, 1, **{facet: changed})
    _node(campaign, 1, second)
    review = _saved(_record(campaign, "review-second", **_review_body(second)))
    _attest(campaign, second, review)
    left, right = _verdict(campaign, 0), _verdict(campaign, 1)
    assert left["status"] == right["status"] == "attested"
    assert compare(left, left)["status"] == "attested"
    comparison = compare(left, right)
    assert comparison["status"] == "rejected" and comparison["changed_facets"] == [facet]


def test_inference_availability_is_required_even_with_a_protected_evaluator(campaign):
    declaration = _declare(campaign, features={"post_target_ingestion": False})
    _node(campaign, 0, declaration)
    review = _saved(_record(campaign, "review", **_review_body(declaration)))
    _attest(campaign, declaration, review)
    verdict = _verdict(campaign, 0)
    assert verdict["status"] == "rejected"
    assert verdict["machine_validation"]["execution_integrity_verified"] is True
    assert verdict["machine_validation"]["unavailable_features"] == ["post_target_ingestion"]
    assert verify(_contract(features={"last_event": None}), job_role="score",
                  execution_integrity_verified=True, expected_direction="max")["status"] == "unknown"


def test_execution_integrity_cannot_override_independent_review(campaign):
    declaration = _declare(campaign, target="next_converted_event")
    _node(campaign, 0, declaration)
    body = _review_body(declaration)
    assert _verdict(campaign, 0)["status"] == "unknown"
    assert _record(campaign, "self-review", **{**body, "reviewer": "Experiment Author"}).status_code == 400
    assert _record(campaign, "agent-review", headers=AGENT, **body).status_code == 403
    assert _record(campaign, "unblinded", **{**body, "inspected_original_first": False}).status_code == 400
    review = _saved(_record(campaign, "review", **{**body, "verdict": "disagrees",
                           "reason": "The original question concerns the immediate next event"}))
    result = _verdict(campaign, 0)
    assert result["status"] == "rejected"
    assert result["machine_validation"]["status"] == "verified"
    assert result["independent_review"]["amendment_id"] == review["amendment_id"]
    assert result["operator_attestation"] is None


def test_technical_recovery_has_no_scientific_obligations(campaign, recwarn):
    declaration = _saved(_record(campaign, "recovery", action="declare", expected_version=0,
                                 contract={"proposer": "operator", "scientific_not_applicable": True}))
    _node(campaign, 0, declaration, role="recovery", artifact=True)
    result = _verdict(campaign, 0)
    assert result["status"] == "unknown" and result["applicable"] is False
    assert result["reason"] == "scientific_not_applicable"
    assert result["machine_validation"] == {"status": "not_applicable"}
    assert result["independent_review"] is result["operator_attestation"] is None
    _node(campaign, 1, declaration, role="fit")
    assert _verdict(campaign, 1)["status"] == "rejected"
    assert not recwarn


def test_artifact_vectors_remain_separate_from_node_scalar_and_ranking(campaign):
    client, _, _, store = campaign
    declaration = _declare(campaign)
    _node(campaign, 0, declaration, artifact=True)
    _node(campaign, 1, declaration, artifact=True)
    payload = _arrays(0)[0]
    uploads = []
    for node in (0, 1):
        response = _upload(client, "camp", store, node, payload, expected_attempt=0,
                           measured_check={"metric": "FUR@200", "node_metric": "FUR@200"})
        assert response.status_code == 200, response.text
        uploads.append(response.json()["upload"])
    upload = uploads[0]
    review = _saved(_record(campaign, "review", **_review_body(declaration)))
    _attest(campaign, declaration, review)
    test_id = upload["test_id"]
    board_url = f"/api/shared-tests/{test_id}"
    board = client.get(board_url, params={"metric": "FUR@200"}, headers=OWNER).json()
    assert all(r["scientific_rank"] is None for r in board["entries"])
    assert all(r["scientific_comparability"] == "unknown" for r in board["entries"])

    binding = {"upload_id": upload["upload_id"], "source_sha256": upload["source"]["sha256"],
               "test_id": test_id, "metric": "FUR@200", "node_id": 0, "attempt": 0}
    review = _saved(_record(campaign, "review-vector", **_review_body(declaration, vector_bindings=[binding])))
    _attest(campaign, declaration, review)
    board = client.get(board_url, params={"metric": "FUR@200"}, headers=OWNER).json()
    assert {r["node_id"]: r["scientific_rank"] for r in board["entries"]} == {0: 1, 1: None}
    report = store.append("report_generated", {"content": {"key_metrics": {
        "metrics": [{"key": "FUR@200", "test_id": test_id}],
        "nodes": [{"node_id": 0, "node_generation": 0}, {"node_id": 1, "node_generation": 0}],
    }}})
    view = client.get(f"/api/runs/camp/report/versions/{report.seq}/metric-bindings",
                      params={"expected_generation": _gen(store)}, headers=OWNER).json()
    vector = view["bindings"][0]["uploads"][0]
    assert vector["source"]["sha256"] == hashlib.sha256(payload).hexdigest()
    assert vector["attempt_verified"] and vector["consistency"] == "no_measured_value"
    assert vector["evaluation_faithfulness"]["binding"] == binding
    assert vector["evaluation_faithfulness"]["status"] == "attested"
    assert view["bindings"][1]["uploads"][0]["evaluation_faithfulness"]["status"] == "unknown"
    assert view["bindings"][0]["evaluation_faithfulness"]["status"] == "unknown"
    node = fold(store.read_all()).nodes[0]
    assert node.metric is None and not node.extra_metrics


def test_amendment_facets_and_post_result_versions(campaign, monkeypatch):
    client, repo, rd, store = campaign
    first = _declare(campaign)
    _node(campaign, 0, first, finish=False)
    commands = client.app.state.looplab.commands
    monkeypatch.setattr(commands, "engine_liveness", lambda _rd: True)
    second = _declare(campaign, 1, cohort="another cohort")
    store.append("node_evaluated", {"node_id": 0, "metric": .5})
    assert _verdict(campaign, 0)["contract_version"] == 1
    review = _saved(_record(campaign, "review", **_review_body(first)))
    assert _verdict(campaign, 0)["status"] == "unknown"
    _attest(campaign, first, review)
    assert _verdict(campaign, 0)["status"] == "attested"
    third = _declare(campaign, 2, data_sha256=None)
    assert third["payload"]["packet"]["version"] == second["payload"]["packet"]["version"] + 1
    assert _verdict(campaign, 0)["contract_digest"] == first["payload"]["contract_digest"]
    _node(campaign, 1, third)
    review = _saved(_record(campaign, "review-third", **_review_body(third)))
    _attest(campaign, third, review)
    assert _verdict(campaign, 1)["status"] == "unknown"
    same = _saved(_amend(client, "camp", store, "experiment", experiment=_experiment()))
    # A budget receipt has the same journal semantics without running a budget command in this test.
    budget = {"kind": "budget", "run_uid": "uid-camp", "version": same["version"] + 1}
    rows, _ = read_journal(rd)
    assert protocol_comparison([*rows, budget], "uid-camp", third["version"], budget["version"]) == {
        "same_protocol": True, "changed_facets": [],
    }
    update = {"expected": ["python", "score.py"], "command": ["python", "score.py", "--quiet"]}
    assert _amend(client, "camp", store, "task", task={"eval_command": update}).status_code == 409
    monkeypatch.setattr(commands, "engine_liveness", lambda _rd: False)
    task = _saved(_amend(client, "camp", store, "task", task={"eval_command": update}))
    before = hashlib.sha256((repo / "train.py").read_bytes()).hexdigest()
    files = _saved(_amend(client, "camp", store, "files", files=[
        {"path": "train.py", "content": "lr = 2e-3\n", "expected_sha256": before},
    ]))
    rows, _ = read_journal(rd)
    comparison = protocol_comparison(rows, "uid-camp", same["version"], files["version"])
    assert comparison == {"same_protocol": False, "changed_facets": [
        {"amendment_id": task["amendment_id"], "version": task["version"],
         "facets": ["task.eval_command"]},
        {"amendment_id": files["amendment_id"], "version": files["version"],
         "facets": ["files:train.py"]},
    ]}
    assert protocol_comparison([], "uid-camp", 0, 2)["same_protocol"] is None
    assert _record(campaign, "stale", action="declare", expected_version=2,
                   contract=_contract().model_dump()).status_code == 409
