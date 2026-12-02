from looplab.events.fidelity_agreement import FidelityPolicy
from looplab.search.proxy import ProxyScorer
from looplab.trust.decision_power import decision_power


def test_banned_fidelity_budget_refuses_promotion_and_proxy_pruning():
    policy = FidelityPolicy(banned_steps=[2875])
    evidence = {"retained": "retained", "rejected": "rejected"}
    cheap = {"retained": 0.8, "rejected": 0.6}
    assert policy.assess(steps=2875, dispositions=evidence, cheap_scores=cheap,
                         full_scores=cheap)["status"] == "BLOCKED"
    calibrated = policy.assess(steps=3000, dispositions=evidence, cheap_scores=cheap,
                               full_scores=cheap)
    assert policy.allows("promote", steps=3000, calibration=calibrated)
    assert not policy.allows("promote", steps=2875, calibration=calibrated)
    scorer = ProxyScorer(kill_fraction=0.5, fidelity_policy=policy, proxy_steps=2875,
                         calibration=calibrated)
    assert not scorer.should_skip(None, None, 0.0)


def test_survivor_only_and_missing_rejected_full_runs_are_unknown():
    policy = FidelityPolicy()
    full = {"a": 0.8, "b": 0.7}
    for dispositions in ({"a": "retained", "b": "retained"},
                         {"a": "retained", "b": "retained", "c": "rejected"}):
        result = policy.assess(steps=3000, dispositions=dispositions,
                               cheap_scores={**full, "c": 0.6}, full_scores=full)
        assert result["status"] == "UNKNOWN"
        assert not policy.allows("prune", steps=3000, calibration=result)


def test_clustered_power_and_tost_with_noise_floor():
    wide = decision_power([0.0, 0.0, 1.0, 1.0], [0.5] * 4, ["a", "a", "b", "b"], delta=0.1)
    assert wide["clusters"] == 2 and wide["mde"] > 0.1
    assert wide["status"] == "underpowered_unknown" and wide["equivalent"] is False
    precise = decision_power([0.501, 0.499] * 25, [0.5] * 50, list(range(50)), delta=0.01,
                             aa_deltas=[-0.0001, 0.0001], seed_deltas=[-0.0002, 0.0002])
    assert precise["equivalent"] and precise["power"] >= 0.8
    noisy = decision_power([0.501, 0.499] * 25, [0.5] * 50, list(range(50)), delta=0.01,
                           aa_deltas=[-0.02, 0.02], seed_deltas=[-0.03, 0.03])
    assert noisy["status"] == "underpowered_unknown" and noisy["equivalent"] is False
