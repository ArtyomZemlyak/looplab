import math
from graphlib import CycleError
from types import SimpleNamespace

import pytest

from looplab.events.eventstore import EventStore, iter_event_jsonl
from looplab.events.fidelity_agreement import spearman_rho
from looplab.events.invalidation import invalidated, validate_publication
from looplab.events.traceview import hydrate_inputs
from looplab.judgebench.score import score_dataset
from looplab.judgebench.trajectory_score import band_for, check_band, run_trials, validate_band
from looplab.search.foresight import _Ranking, _sanitize_ranking, foresight_scoreboard
from looplab.search.proxy import ProxyScorer
from looplab.trust.decision_power import decision_power
from looplab.trust.paired import (
    PairedInputError, cluster_bootstrap, mean_with_ci, paired_mean_delta,
)


@pytest.mark.parametrize("tail", [b'{"seq":1', b'{"seq":1}\n', b'\xff\n'])
def test_withdrawal_survives_corrupt_tail(tmp_path, tail):
    store = EventStore(tmp_path / "events.jsonl")
    store.append("evidence_invalidated", {"subject": "a", "reason": "withdrawn"})
    with (tmp_path / "events.jsonl").open("ab") as stream:
        stream.write(tail)
    events = store.read_all()
    assert len(list(iter_event_jsonl(tmp_path / "events.jsonl"))) == len(events) == 1
    assert invalidated(events, {"a": ["b"], "b": ["a"]}) == {
        "a": "INVALIDATED", "b": "STALE",
    }
    with pytest.raises(CycleError):
        validate_publication("a", dependencies={"a": ["b"], "b": ["a"]},
                             evidence=set(), events=[])


def test_trace_delta_tail_preserves_shortened_prefix():
    def span(index, parent, carry):
        return {"span_id": str(index), "kind": "generation", "attributes": {
            "input_from": parent, "input_carry": carry,
            "input": [{"role": "user", "content": str(index)}],
        }}

    spans = [span(0, None, 0)] + [span(i, str(i - 1), i) for i in range(1, 1200)]
    spans.append(span(1200, "1199", 2))
    projected = hydrate_inputs(spans[::-1], _normalized=True)
    assert [m["content"] for m in projected[0]["attributes"]["input"]] == ["0", "1", "1200"]
    assert [m["content"] for m in projected[1]["attributes"]["input"]] == [
        str(i) for i in range(1136, 1200)
    ]


def test_paired_precision_and_undefined_single_cluster():
    assert mean_with_ci([1e200, -1e200], [1, 2])["se"] == pytest.approx(1e200)
    assert mean_with_ci([1e-200, -1e-200], [1, 2])["se"] / 1e-200 == pytest.approx(1)
    assert mean_with_ci([0.1] * 3, [1, 2, 3])["se"] == 0
    assert mean_with_ci([1e308, 1e308], [1, 2])["estimate"] == 1e308
    assert math.isnan(paired_mean_delta([0], [0], [1])["p_two_sided"])
    with pytest.raises(PairedInputError):
        cluster_bootstrap("mean", {"t": [math.inf], "c": [0]}, [1])


@pytest.mark.parametrize("alpha", [1e-30, math.ulp(0.0), 0.49999999999999994])
def test_power_extreme_alpha(alpha):
    result = decision_power([1, 0], [0, 0], [1, 2], delta=1, alpha=alpha)
    assert math.isfinite(result["mde"]) and 0 <= result["power"] <= 1
    assert all(map(math.isfinite, result["tost_ci"]))


def test_bootstrap_seed_and_nonpositive_denominator():
    vectors = {"nt": [1, 1], "dt": [-1, 2], "nc": [1, 1], "dc": [-1, 2]}
    result = cluster_bootstrap("ratio", vectors, [1, 2], replicates=100, seed=7)
    assert result == cluster_bootstrap("ratio", vectors, [1, 2], replicates=100, seed=7)
    assert 0 < result["replicates"] < 100
    assert "unavailable" in cluster_bootstrap(
        "ratio", vectors, [1, 2], replicates=100, seed=7, relative=True,
    )


def test_rankers_ignore_nonfinite_evidence():
    from looplab.core.models import Idea, Node, NodeStatus, RunState
    from looplab.core.numeric import euclidean
    from looplab.search.proxy import pairwise_accuracy

    assert euclidean({"a": -1e200}, {"a": 1e200}, ["a"]) == 2e200
    assert ProxyScorer._numeric({"x": "nan", "y": "2", "z": math.inf}) == {"y": 2.0}
    assert ProxyScorer(math.nan).kill_fraction == 0
    assert spearman_rho([0, math.nan, 2], [0, 1, 2]) is None
    ranking = SimpleNamespace(order=[True, 0, 0], confidence=math.inf, reason=14)
    assert _sanitize_ranking(ranking, 2) == ([0, 1], 0.0, "")
    huge_conf = SimpleNamespace(order=[1, 0], confidence=10**400, reason="ok")
    assert _sanitize_ranking(huge_conf, 2) == ([1, 0], 0.0, "ok")
    assert _sanitize_ranking(_Ranking(order=[True]), 2) is None
    assert foresight_scoreboard(SimpleNamespace(foresight_selected=[{"node_id": 1}]), 0) == ""
    state = RunState(
        run_id="r", task_id="t", goal="g", direction="max",
        nodes={
            0: Node(id=0, operator="draft", idea=Idea(operator="draft"),
                    status=NodeStatus.evaluated, metric=0.2),
            1: Node(id=1, operator="draft", idea=Idea(operator="draft"),
                    status=NodeStatus.evaluated, metric=0.8),
        },
    )
    state.proxy_scores = {0: True, 1: 10**400}
    assert pairwise_accuracy(state)["scored"] == 0


def test_judgebench_invalid_answer_is_unanswered():
    report = score_dataset([{"case_id": "bad"}], lambda _: {"status": []})
    assert report.unanswered == ["bad"]
    assert report.label_accuracy is None

def test_judgebench_empty_trials_and_nonfinite_bands(tmp_path):
    case = {"case_id": "empty", "band": {"min_pass_rate": 0, "max_cost_usd": math.inf}}
    report = run_trials(case, tmp_path, trials=0)
    assert report.trials == 0
    assert check_band(report, band_for(case))[0].status == "fail"
    assert validate_band(case) == ["max_cost_usd must be finite and nonnegative"]
