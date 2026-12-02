from dataclasses import asdict

import pytest

from looplab.core.admission_registry import (AdmissionRefusal, ProvenProblem, bind_bug_fix,
                                            check_pre_lease_admission,
                                            register_killed_hypothesis)
from looplab.engine.memory import project_layered_memory
from looplab.harness.scientific_gates import sign_receipt


def test_strict_fix_must_have_executed_signed_test(monkeypatch):
    problem = ProvenProblem("P-1", "Paired recall loss of 1 pp", ["run:1"], 1.0, ["H-1"])
    registry = {"version": 2, "proven_problems": [asdict(problem)], "bugs": [
        {"bug_id": "B-1", "affected_stages": ["fit"]}]}
    assert check_pre_lease_admission(registry, stage="prepare")["admitted"]
    with pytest.raises(AdmissionRefusal, match="B-1"):
        check_pre_lease_admission(registry, stage="fit")
    args = {"fix_commit": "abc123", "verification_test": "regression"}
    with pytest.raises(AdmissionRefusal, match="CPU receipt|key reference"):
        bind_bug_fix(registry, "B-1", **args)
    key = b"bug-test-signer"
    monkeypatch.setenv("LOOPLAB_FIX_TEST_KEY", key.decode())
    receipt = dict(version=1, kind="bug_fix", bug_id="B-1", fix_commit="abc123",
                   test="regression", cuda_visible_devices="", passed=True, exit_code=0,
                   tests_run=1)
    receipt["signature"] = sign_receipt(receipt, key)
    fixed = bind_bug_fix(registry, "B-1", **args, verification_receipt=receipt,
                         key_env="LOOPLAB_FIX_TEST_KEY")
    assert fixed["proven_problems"] == [asdict(problem)]
    assert check_pre_lease_admission(fixed, stage="fit")["admitted"]
    fixed["bugs"][0]["verification_receipt"]["tests_run"] = 0
    with pytest.raises(AdmissionRefusal):
        check_pre_lease_admission(fixed, stage="fit")


def test_versioned_factors_keep_retry_and_rename_semantics():
    registry = register_killed_hypothesis({"version": 2}, kill_id="K-1", title="Original",
                                         factors={"width": 3}, reason="Measured regression")
    assert registry["kill_list"][0]["factor_schema_version"] == 1
    with pytest.raises(AdmissionRefusal, match="K-1"):
        check_pre_lease_admission(registry, stage="fit", factors={"title": "New", "width": 3})
    assert check_pre_lease_admission(registry, stage="fit", factors={"width": 3},
                                     technical_retry=True)["admitted"]


def test_layered_memory_uses_dated_supersession_and_utf8_limit():
    old = {"id": "old", "topic": "sampling", "date": "2026-01-01", "text": "old text"}
    new = {**old, "id": "new", "date": "2026-02-01", "text": "new text", "supersedes": "old"}
    rows = [new, old]
    projection = project_layered_memory(index="map", current="я" * 6000, decisions=rows)
    assert projection["policy"] == {"sampling": new}
    assert projection["journal"] == [old]
    with pytest.raises(ValueError, match="UTF-8"):
        project_layered_memory(index="map", current="я" * 6001, decisions=rows)
    with pytest.raises(ValueError, match="supersedes"):
        project_layered_memory(index="map", current="", decisions=[{**new, "topic": "other"}, old])
