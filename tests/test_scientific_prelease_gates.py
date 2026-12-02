from copy import deepcopy
from unittest.mock import Mock

import pytest

from looplab.core.admission_registry import AdmissionRefusal, check_pre_lease_admission
from looplab.harness.external_attempts import wrap_command
from looplab.harness.scientific_gates import sign_receipt


@pytest.fixture
def gate_registry(monkeypatch):
    key = b"trusted-test-key"
    monkeypatch.setenv("LOOPLAB_GATE_TEST_KEY", key.decode())
    expected = {f"{name}_sha256": "a" * 64
                for name in ("validator", "source", "config", "batch")}
    expected["expected_channels"] = ["left", "right"]
    policy = []
    for kind in ("activity", "data"):
        payload = {
            **deepcopy(expected), "kind": kind, "version": 1, "cuda_visible_devices": "",
            "passed": True, "negative_self_tests": {"corruption": True},
            "checks": [{"channel": name, "passed": True, "gradient": 0.1, "ablation_delta": -0.5}
                       for name in expected["expected_channels"]],
        }
        payload["signature"] = sign_receipt(payload, key)
        policy.append({"kind": kind, "expected": expected, "receipt": payload,
                       "key_env": "LOOPLAB_GATE_TEST_KEY"})
    return {"version": 2, "scientific_gates": {"fit": policy}}, key


def test_signed_activity_and_data_allow_the_gate(gate_registry):
    registry, _ = gate_registry
    assert check_pre_lease_admission(registry, stage="fit")["admitted"] is True


@pytest.mark.parametrize("fault", ["empty", "missing", "gradient", "nan", "source", "config",
                                   "self_test", "spoof", "cuda", "tamper"])
def test_scientific_refusal_precedes_allocator(tmp_path, gate_registry, fault):
    registry, key = gate_registry
    spec = registry["scientific_gates"]["fit"][0]
    row = spec["receipt"]
    if fault == "empty":
        row["checks"] = []
    elif fault == "missing":
        row["checks"].pop()
    elif fault == "gradient":
        row["checks"][0]["gradient"] = 0
    elif fault == "nan":
        row["checks"][0]["ablation_delta"] = float("nan")
    elif fault in ("source", "config"):
        row[f"{fault}_sha256"] = "b" * 64
    elif fault == "self_test":
        row["negative_self_tests"]["corruption"] = False
    elif fault == "spoof":
        row = spec["receipt"] = {"pass": True}
    elif fault == "cuda":
        row["cuda_visible_devices"] = "0"
    else:
        row["checks"][0]["gradient"] = 0.2
    if fault not in ("spoof", "tamper"):
        row["signature"] = sign_receipt(row, key)
    allocator = Mock(side_effect=AssertionError("allocated before gate"))
    with pytest.raises(AdmissionRefusal) as exc:
        wrap_command(name="scientific-gate", argv=["echo", "ok"], cwd=tmp_path,
                     run_root=tmp_path / "runs", gpus="auto:1", stage="fit",
                     admission_registry=registry, allocator_factory=allocator)
    assert exc.value.code == "scientific_gate_refused"
    allocator.assert_not_called()


def test_data_gate_rejects_a_zero_response_before_allocator(tmp_path, gate_registry):
    registry, key = gate_registry
    spec = registry["scientific_gates"]["fit"][1]
    spec["receipt"]["checks"][0]["gradient"] = 0
    spec["receipt"]["signature"] = sign_receipt(spec["receipt"], key)
    allocator = Mock(side_effect=AssertionError("allocated before gate"))
    with pytest.raises(AdmissionRefusal) as exc:
        wrap_command(name="scientific-gate", argv=["echo", "ok"], cwd=tmp_path,
                     run_root=tmp_path / "runs", gpus="auto:1", stage="fit",
                     admission_registry=registry, allocator_factory=allocator)
    assert exc.value.code == "scientific_gate_refused"
    allocator.assert_not_called()
