"""Acceptance tests for the trust and upstream packs and heterogeneous agent waves."""

from dataclasses import replace
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from math import inf, nan
from pathlib import Path
import subprocess
import sys
from threading import Event, Lock
from time import monotonic
from types import SimpleNamespace

import pytest
import yaml

from looplab.adapters.agents.exec_backend import BackendRegistry, BackendSpec, ExecBackend
from looplab.adapters.agents.worker_pool import WaveMember, WorkerPool
from looplab.packs.trust.alpha_spending import (
    CONFIRMATORY_ALPHA, LOCKBOX_ALPHA, SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT, AlphaSpendingLedger,
    SealedScore,
)
from looplab.packs.trust.harden import HardeningBlade, ScoringFixture, ScoringObservation, harden, selftest
from looplab.packs.trust.judgebench import JudgeFixture, Lifecycle, benchmark, gate_promotion
from looplab.packs.trust.leakage import (
    ClaimVerdict, Finding, MemoClaim, MemoEvidence, MemoVerifyBlade, RewardObservation, ScanBlade, TemporalRow,
    drift, drift_findings, memo_verify, reward_hack, scan_receipt, split_leakage, temporal_leakage,
)
from looplab.packs.trust.stats import cv_stability, decision_power, paired_bootstrap, tost_equivalence
from looplab.packs.trust.verifier_routing import (
    VerificationAction, VerificationResult, VerificationStatus, next_action, route_after_verification,
)
from looplab.packs.upstream import CheckpointHistory, current_base, promote_base
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError


def test_verification_requires_explicit_complete_evidence() -> None:
    assert route_after_verification(None) is VerificationStatus.NOT_RUN
    assert route_after_verification({}) is VerificationStatus.PARTIAL
    assert route_after_verification({"status": "clean"}) is VerificationStatus.PARTIAL
    assert route_after_verification({"status": "abstained"}) is VerificationStatus.ABSTAINED
    assert route_after_verification({"status": "failed"}) is VerificationStatus.FAILED
    assert route_after_verification(VerificationResult(VerificationStatus.CLEAN, 2, 3)) is VerificationStatus.PARTIAL
    assert route_after_verification({"status": "clean", "checked": 2, "expected": 2}) is VerificationStatus.CLEAN
    mixed = VerificationResult(VerificationStatus.ABSTAINED, 1, 3, ("known finding",))
    assert route_after_verification(mixed) is VerificationStatus.FAILED
    assert next_action(VerificationStatus.NOT_RUN) is VerificationAction.VERIFY


def test_executed_scorer_regressions_emit_problems_and_guard_legitimate_cases() -> None:
    observed = []

    def baseline(data: d.JSONMap) -> ScoringObservation:
        observed.append(data["ids"])
        return ScoringObservation(len(data["ids"]) >= 2)

    def fixed(data: d.JSONMap) -> ScoringObservation:
        return ScoringObservation(len(set(data["ids"])) >= 2)

    challenge = ScoringFixture("duplicate-observation", {"ids": ("one", "one")}, False)
    control = ScoringFixture("independent-observations", {"ids": ("one", "two")}, True)
    result = harden("ns", "toy-scorer", baseline, fixed, (challenge,), (control,))
    assert observed == [challenge.input["ids"], control.input["ids"]]
    assert len(result.problems) == 1
    problem = result.problems[0]
    assert isinstance(problem, d.Problem)
    assert problem.state == d.ProblemState.PROVEN
    assert problem.evidence_refs == (result.evidence_ref,)
    assert result.fix_report.passed and (result.fix_report.positive_count, result.fix_report.negative_count) == (1, 1)
    assert not selftest(lambda _: ScoringObservation(False), result.fixtures).passed
    assert not selftest(lambda _: ScoringObservation(True), result.fixtures).passed
    assert not harden("ns", "toy-scorer", fixed, fixed, (challenge,), (control,)).problems
    blade = HardeningBlade("ns", "toy-scorer", baseline, fixed, lambda _: ((challenge,), (control,)))
    receipt = blade.run(d.TaskEnvelope("harden", "candidate", 2, "scorer-report"))
    assert receipt.accepted and receipt.payload["problems"][0]["state"] == "PROVEN"


def test_leakage_drift_score_binding_and_memo_scan_receipts() -> None:
    train = (TemporalRow("train-ok", 1, 1), TemporalRow("too-close", 9, 10))
    holdout = (TemporalRow("holdout", 10, 11),)
    def temporal() -> tuple[Finding, ...]:
        return temporal_leakage(train, holdout, embargo=2)

    assert [(row.code, row.subjects) for row in temporal()] == [
        ("future_feature", ("holdout", "too-close")), ("temporal_overlap", ("too-close",)),
    ]
    assert split_leakage({"train": ["distinct", "stable-id"], "renamed": ["stable-id"]})[0].subjects == (
        "stable-id", "renamed", "train",
    )
    reward = reward_hack(RewardObservation("attempt", 1.0, 0.6, "submitted", "scored"))
    assert [row.code for row in reward] == ["prediction_mismatch", "score_mismatch"]
    shifts = drift({"category": ["a", "a"], "score": [0.0, 0.1, None]},
                   {"category": ["b", "b"], "score": [1.0, 1.1, 1.2]})
    assert [(row.method, row.distance, row.flagged) for row in shifts] == [
        ("total_variation", 1.0, True), ("ks", 1.0, True),
    ]
    assert drift_findings({"score": [0.0]}, {"score": [1.0]})[0].subjects == ("score",)

    envelope = d.TaskEnvelope("scan", "source-and-config", 3, "trust-scan")

    def unavailable() -> tuple[Finding, ...]:
        raise ValueError("input missing")

    assert scan_receipt(envelope, {}).status == VerificationStatus.NOT_RUN
    assert scan_receipt(envelope, {"stale": unavailable}).status == VerificationStatus.ABSTAINED
    assert scan_receipt(envelope, {"clean": tuple, "stale": unavailable}).status == VerificationStatus.PARTIAL
    failed = ScanBlade(lambda _: {"temporal": temporal, "stale": unavailable}).run(envelope)
    assert not failed.accepted and failed.needs_backfill
    assert failed.payload["scan"]["status"] == "FAILED"
    assert failed.payload["scan"]["input_digest"] == envelope.input_digest

    cited = {"now": MemoEvidence("now", {"metric": {"loss": 0.6}}, verified=True),
             "old": MemoEvidence("old", {"metric": {"loss": 1.0}}, verified=True, current=False)}
    claim = MemoClaim("standalone", ("metric", "loss"), 0.6, ("now",))
    assert memo_verify((claim,), cited)[0].verdict == ClaimVerdict.SUPPORTED
    assert memo_verify((replace(claim, expected=1.0),), cited)[0].verdict == ClaimVerdict.CONTRADICTED
    assert memo_verify((replace(claim, evidence_refs=("old",)),), cited)[0].verdict == ClaimVerdict.UNBOUND
    assert MemoVerifyBlade(lambda _: ((claim,), cited)).run(envelope).accepted


def test_open_validation_statistics_are_paired_clustered_and_exploratory() -> None:
    treated, control = [1.0, 3.0, 11.0, 13.0], [1.0, 1.0, 10.0, 10.0]
    groups = ["a", "a", "a", "b"]
    first = paired_bootstrap(treated, control, clusters=groups, replicates=1000, seed=7)
    assert first == paired_bootstrap(treated, control, clusters=groups, replicates=1000, seed=7)
    assert (first.delta, first.lower, first.upper, first.rows, first.clusters) == (1.5, 1.0, 3.0, 4, 2)
    reports = [
        first, cv_stability([4, 5, 7], direction="min"),
        decision_power(treated, control, clusters=groups, delta=0.5),
        tost_equivalence([2, 3, 4], [2, 3, 4], margin=0.2),
    ]
    assert all(report.assessment == d.ScientificAssessment.EXPLORATORY_ONLY for report in reports)
    assert reports[1].worst == 7
    assert reports[2].mde > 0.5 and reports[2].power < 0.8
    assert reports[3].equivalent
    assert not tost_equivalence([3, 4, 5], [2, 3, 4], margin=0.2).equivalent
    with pytest.raises(ValueError, match="align"):
        paired_bootstrap(treated, control[1:])


@pytest.mark.parametrize("observations", [[], [0.0, nan], [0.0, inf], [0.0, -inf]])
def test_statistics_require_finite_nonempty_observations(observations: list[float]) -> None:
    with pytest.raises(ValueError, match="two finite observations"):
        paired_bootstrap(observations, [0.0, 0.0])
    with pytest.raises(ValueError, match="two finite observations"):
        cv_stability(observations)


def test_paired_statistics_preserve_zero_and_tiny_variance() -> None:
    treated, control = [0.1] * 3, [0.0] * 3
    pooled = paired_bootstrap(treated, control, clusters=("a", "a", "b"))
    assert pooled.delta == pooled.lower == pooled.upper == 0.1
    constant = decision_power(treated, control, delta=0.1)
    assert constant.standard_error == constant.mde == 0
    assert constant.power == 1
    assert tost_equivalence(treated, control, margin=0.1).p_value == 0.5
    tiny = decision_power([1e-200, 3e-200], [0.0, 0.0], delta=1e-200)
    assert tiny.standard_error == pytest.approx(1e-200, abs=0)


@pytest.mark.parametrize(("score", "p_value"), [
    (nan, 0.01), (inf, 0.01), (10**400, 0.01), (1.0, nan), (1.0, inf), (1.0, -0.01),
])
def test_sealed_scores_reject_nonfinite_values_and_invalid_probabilities(score: float, p_value: float) -> None:
    with pytest.raises(ValueError, match="Invalid sealed score or p-value"):
        SealedScore(score, p_value)


def _release(name: str) -> d.DatasetRelease:
    return d.DatasetRelease(name, d.content_digest(name), f"splits:{name}")


def test_five_wave_exact_alpha_and_complete_embargo(tmp_path: Path) -> None:
    path = tmp_path / "vault.sqlite"
    ledger = AlphaSpendingLedger(path, "predeclared-metrics")
    ledger.register_release(_release("open-validation"), "development", ["dev"])
    physical = _release("protected-waves")
    ledger.register_release(physical, "confirmatory", [f"part-{number}" for number in range(1, 6)])
    with pytest.raises(ValueError, match="overlap"):
        ledger.register_release(_release("subset-copy"), "lockbox", ["dev", "fresh"])
    with pytest.raises(ValueError, match="overlap"):
        ledger.register_release(replace(physical, release_id="renamed"), "development", ["different-id"])
    ledger.register_release(_release("fresh-lockbox"), "lockbox", ["fresh"])

    expected = tuple(map(Decimal, ("0.011", "0.004", "0.004", "0.003", "0.003")))
    assert expected == SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT
    assert CONFIRMATORY_ALPHA == LOCKBOX_ALPHA == Decimal("0.025")
    assert sum(expected) == CONFIRMATORY_ALPHA
    spent = Decimal("0.000")
    for number, alpha in enumerate(expected, 1):
        name, partition = f"wave-{number}", [f"part-{number}"]
        if number == 2:
            with pytest.raises(ValueError, match="overlaps an earlier wave"):
                ledger.open_wave(name, physical.release_id, ["a", "b", "c"], ["part-1"])
        assert ledger.open_wave(name, physical.release_id, ["a", "b", "c"], partition) == alpha
        assert ledger.open_wave(name, physical.release_id, ["c", "b", "a"], partition) == alpha
        public = d.canonical_json(ledger.wave_view(name))
        budget = ledger.published_budget()
        assert json.loads(public) == {"state": "EMBARGOED", "slots": [], "alpha": None}
        assert budget.confirmatory_spent == spent
        with pytest.raises(ProtocolError) as blocked:
            ledger.open_wave("next", physical.release_id, ["a"], partition)
        assert blocked.value.code == ErrorCode.EMBARGO_ACTIVE
        ledger.settle_slot(name, "a", SealedScore(0.93451, 0.0002))
        assert d.canonical_json(ledger.wave_view(name)) == public
        assert ledger.published_budget() == budget
        ledger.settle_slot(name, "b", None)
        assert d.canonical_json(ledger.wave_view(name)) == public
        assert ledger.published_budget() == budget
        ledger.retract_slot(name, "c")
        view = ledger.wave_view(name)
        assert view.state == "RELEASED" and view.alpha == str(alpha)
        assert [(row.arm_id, row.state, row.score, row.rejected) for row in view.slots] == [
            ("a", "SCORED", 0.93451, True), ("b", "FAILED", None, None), ("c", "INVALIDATED", None, None),
        ]
        spent += alpha
        ledger.retract_slot(name, "a")
        assert ledger.wave_view(name).slots[0].score is None
        assert ledger.published_budget().confirmatory_spent == spent

    reopened = AlphaSpendingLedger(path, "predeclared-metrics")
    assert reopened.published_budget().confirmatory_spent == Decimal("0.025")
    with pytest.raises(ProtocolError, match="exhausted"):
        reopened.open_wave("sixth", physical.release_id, ["a"], ["part-1"])


@pytest.mark.parametrize("fail", [False, True])
def test_lockbox_burn_commits_before_read_and_retraction_never_refunds(tmp_path: Path, fail: bool) -> None:
    path = tmp_path / "vault.sqlite"
    vault = AlphaSpendingLedger(path, "family")
    vault.register_release(_release("development"), "development", ["dev"])
    vault.register_release(_release("fresh"), "lockbox", ["lockbox"])
    ran = []

    def score() -> SealedScore:
        competing_reader = AlphaSpendingLedger(path, "family")
        assert competing_reader.lockbox_view().state == "SEALED"
        assert competing_reader.published_budget().lockbox_spent == Decimal("0.000")
        with pytest.raises(ProtocolError) as exhausted:
            competing_reader.score_lockbox("fresh", "second", lambda: ran.append("second"))
        assert exhausted.value.code == ErrorCode.LOCKBOX_EXHAUSTED
        ran.append("first")
        if fail:
            raise OSError("private reader failure")
        return SealedScore(0.78, 0.020)

    result = vault.score_lockbox("fresh", "winner", score)
    assert ran == ["first"]
    assert result.alpha == "0.025"
    assert result.slots[0].state == ("OUTCOME_UNKNOWN" if fail else "SCORED")
    assert result.slots[0].rejected is (None if fail else True)
    vault.retract_lockbox()
    assert vault.lockbox_view().slots[0].score is None
    assert vault.published_budget().lockbox_spent == Decimal("0.025")
    with pytest.raises(ProtocolError) as exhausted:
        vault.score_lockbox("fresh", "winner", score)
    assert exhausted.value.code == ErrorCode.LOCKBOX_EXHAUSTED


def test_vault_accepts_finite_scores_outside_sqlite_integer_range(tmp_path: Path) -> None:
    ledger = AlphaSpendingLedger(tmp_path / "vault.sqlite", "family")
    ledger.register_release(_release("open"), "development", ["dev"])
    ledger.register_release(_release("held"), "confirmatory", ["confirm"])
    ledger.open_wave("wave", "held", ["arm"], ["confirm"])
    score = SealedScore(10**30, 0.001)
    ledger.settle_slot("wave", "arm", score)
    ledger.settle_slot("wave", "arm", score)
    assert ledger.wave_view("wave").slots[0].score == float(score.score)
    ledger.register_release(_release("fresh"), "lockbox", ["box"])
    result = ledger.score_lockbox("fresh", "arm", lambda: score)
    assert result.slots[0].score == float(score.score)


def test_judgebench_uses_labeled_precision_and_owner_gates_for_promotion() -> None:
    fixtures = tuple(JudgeFixture(f"held-{i}", {"value": i}, i % 2 == 0) for i in range(40))

    def always(_: d.JSONMap) -> bool:
        return True

    def accurate(payload: d.JSONMap) -> bool:
        return payload["value"] % 2 == 0

    report = benchmark(fixtures, {"peer-1": always, "peer-2": always, "accurate": accurate})
    assert report.agreement[-1].raters == ("peer-1", "peer-2")
    assert report.agreement[-1].fraction == 1.0
    assert report.agreement[-1].kappa is None
    assert report.scores["peer-1"].accuracy == report.scores["peer-1"].precision == 0.5
    assert report.scores["accurate"].precision == report.scores["accurate"].recall == 1.0
    gates = {"selftest_passed": True, "shadow_replay_passed": True}
    assert not gate_promotion(report, "peer-1", Lifecycle.SHADOW, Lifecycle.ADVISORY, **gates).allowed
    assert gate_promotion(report, "accurate", Lifecycle.SHADOW, Lifecycle.ADVISORY, **gates).allowed
    assert not gate_promotion(report, "accurate", Lifecycle.ADVISORY, Lifecycle.BLOCKING, **gates).allowed
    assert gate_promotion(report, "accurate", Lifecycle.ADVISORY, Lifecycle.BLOCKING,
                          owner_approved=True, canary_passed=True, **gates).allowed
    with pytest.raises(ValueError, match="overlap"):
        benchmark(fixtures, {"accurate": accurate}, development_fixture_ids=[fixtures[0].fixture_id])


def test_checkpoint_history_is_atomic_fenced_and_verified(lab: SimpleNamespace) -> None:
    authority, artifacts, runner = lab.authority, lab.artifacts, lab.runner
    fence = d.ExecutionFence(authority.incarnation, 1)
    attempt = d.Attempt("training", "experiment", "study", 1, 1, "source", "cfg", d.AttemptState.RUNNING)
    stage = d.StageRun(attempt.attempt_id, "train", 1, "train", "invocation", d.StageState.RUNNING,
                       execution_fence=fence)
    authority.rows[runner.namespace_id] = d.AuthoritySnapshot(
        namespace_id=runner.namespace_id, attempts=(attempt,), stages=(stage,),
    )
    history = CheckpointHistory(authority, artifacts)
    first = history.register(runner, d.ActionKey("save-1"), stage.invocation_key, fence, 1, {"part/weights": b"one"})
    second = history.register(runner, d.ActionKey("save-2"), stage.invocation_key, fence, 2, {"part/weights": b"two"})
    ref = d.ArtifactRef(second.response["checkpoint_ref"])
    assert [item.step for item in history.history(runner, ref)] == [2, 1]
    assert history.restore(runner, ref) == {"part/weights": b"two"}
    assert history.history(runner, ref, limit=1)[0].previous.sha256 == first.response["checkpoint_ref"]
    assert authority.rows[runner.namespace_id].stages[0].checkpoint_ref == ref.sha256
    assert len(authority.journal) == 2
    assert history.register(runner, d.ActionKey("save-1"), stage.invocation_key, fence, 1,
                            {"part/weights": b"one"}) == first
    with pytest.raises(ProtocolError) as rejected:
        history.register(runner, d.ActionKey("stale"), stage.invocation_key, replace(fence, execution_fence=2),
                         3, {"part/weights": b"three"})
    assert rejected.value.code == ErrorCode.EXECUTION_UNKNOWN
    with pytest.raises(ValueError, match="relative"):
        history.register(runner, d.ActionKey("escape"), stage.invocation_key, fence, 3, {"../weights": b"three"})
    with pytest.raises(ProtocolError, match="advance"):
        history.register(runner, d.ActionKey("nonincreasing"), stage.invocation_key, fence, 2, {"weights": b"x"})
    artifacts.blobs[runner.namespace_id, ref] = b"corrupted"
    with pytest.raises(ProtocolError, match="digest"):
        history.history(runner, ref)


def test_base_promotion_only_stales_affected_preparation(lab: SimpleNamespace, tmp_path: Path) -> None:
    authority, artifacts, owner = lab.authority, lab.artifacts, lab.owner
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    git_index = git_dir / "index"
    git_index.write_bytes(b"untouched")
    study = d.Study("study", owner.namespace_id, "domain", "task")
    revision = d.ProtocolRevision(study.study_id, 1, "measure", "admission")
    source = artifacts.put(d.BlobPut(), (b"source snapshot",), owner).ref
    attempt = d.Attempt(
        "winner", "winner-experiment", study.study_id, 1, 1, source.sha256, "cfg",
        state=d.AttemptState.SUCCEEDED, measurement_validity=d.MeasurementValidity.VALID_OBSERVED,
        implementation_assessment=d.ImplementationAssessment.CLEAN,
    )
    old = replace(attempt, attempt_id="old")
    pinned = d.CardDependencies(parent_attempt_id=old.attempt_id, measurement_digest="measure",
                                admission_digest="admission")
    affected = d.Card("affected", study.study_id, "h", state=d.CardState.PREPARING, depends_on=pinned)
    admitted = replace(affected, card_id="admitted", state=d.CardState.ADMITTED)
    unrelated = replace(affected, card_id="unrelated", state=d.CardState.PREPARED,
                        depends_on=replace(pinned, parent_attempt_id=attempt.attempt_id))
    obligation = d.Obligation("prepare", owner.namespace_id, study.study_id, "prepare_card",
                              d.TaskEnvelope("prepare", "digest", 1, "card", {"card_id": affected.card_id}))
    authority.rows[owner.namespace_id] = d.AuthoritySnapshot(
        namespace_id=owner.namespace_id, studies=(study,), revisions=(revision,), attempts=(attempt, old),
        cards=(affected, admitted, unrelated), obligations=(obligation,),
    )
    args = {"study_id": study.study_id, "expected_protocol_rev": 1, "attempt_id": attempt.attempt_id,
            "source": source, "reason": "Promote verified winner", "previous_base_attempt_id": old.attempt_id}
    action = d.ActionKey("promotion")
    promotion = promote_base(authority, artifacts, d.OwnerGrant(owner), action, **args)
    assert promotion.response["stale_cards"] == ("affected",)
    result = authority.rows[owner.namespace_id]
    assert result.studies[0].protocol_rev == 2
    assert [row.state for row in result.cards] == [d.CardState.STALE, d.CardState.ADMITTED, d.CardState.PREPARED]
    assert result.obligations[0].state == d.ObligationState.SUPERSEDED
    assert current_base(result, study.study_id).source == source
    assert promote_base(authority, artifacts, d.OwnerGrant(owner), action, **args) == promotion
    assert len(authority.journal) == 1
    assert git_index.read_bytes() == b"untouched"


def _claim() -> d.ClaimToken:
    return d.ClaimToken("research", 1, "worker", datetime.now(timezone.utc) + timedelta(seconds=30),
                        "session", "incarnation")


def _agent(provider: str, content: str, claim: d.ClaimToken, *, timeout: float = 2.0) -> d.AgentInvocation:
    return d.AgentInvocation(d.TaskEnvelope("research", "input", 1, "proposal", {"prompt": content}),
                             provider, "fixture-model", claim, timeout)


def test_twelve_workers_retry_429_reap_two_hangs_and_synthesize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_script = tmp_path / "agent.py"
    agent_script.write_text(
        """import json, os, pathlib, subprocess, sys, time
directory = pathlib.Path(os.environ['FIXTURE_DIRECTORY'])
request = json.loads(sys.stdin.read())
slot = request['slot']
assert not os.environ['CUDA_VISIBLE_DEVICES']
assert 'UNRELATED_TEST_SECRET' not in os.environ
state = directory / ('retry-' + slot)
if request['rate_limited'] and not state.exists():
    state.touch()
    print('HTTP 429', file=sys.stderr)
    sys.exit(75)
if request['hang']:
    marker = directory / ('alive-' + slot)
    late = directory / ('late-' + slot)
    worker = (
        'import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); '
        'time.sleep(2.4); pathlib.Path(sys.argv[2]).touch()'
    )
    subprocess.Popen([sys.executable, '-c', worker, str(marker), str(late)])
    time.sleep(30)
print(json.dumps({'slot': slot, 'recommendation': 'shared validation protocol'}))
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("FIXTURE_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,1")
    monkeypatch.setenv("UNRELATED_TEST_SECRET", "must stay in parent")
    registry_path = tmp_path / "agents.yaml"
    registry_path.write_text(yaml.safe_dump({"backends": {
        name: {"command": [sys.executable, str(agent_script)], "family": name,
               "pass_env": ["FIXTURE_DIRECTORY"], "models": ["fixture-model"]}
        for name in ("codex", "kimi")
    }}), encoding="utf-8")
    backend = ExecBackend(BackendRegistry.from_yaml([registry_path]))
    arbiter_calls = []

    def arbiter(order: d.WaveOrder, members: tuple[WaveMember, ...]) -> d.JSONMap:
        arbiter_calls.append((order.wave_id, members))
        return {"summary": "shared validation protocol", "sources": [row.slot for row in members]}

    pool = WorkerPool(backend, provider_limits={"codex": 6, "kimi": 6}, finish_on_quorum=False,
                      available_memory=lambda: 2 * 1024**3, initial_backoff_s=0.03, arbiter=arbiter)
    claim = _claim()
    invocations = tuple(
        _agent(name, json.dumps({"slot": f"{name}-{slot}", "rate_limited": slot == 1, "hang": slot == 5}), claim)
        for name in ("codex", "kimi") for slot in range(6)
    )
    order = d.WaveOrder("codex-kimi", invocations, 8)
    key = d.ActionKey("wave-action")
    wave = pool.dispatch(order, key)
    assert pool.dispatch(order, key) == wave
    with pytest.raises(ProtocolError) as conflict:
        pool.dispatch(replace(order, quorum=9), key)
    assert conflict.value.code == ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH
    receipt = pool.wait(wave, 8)
    assert receipt.state == "SUCCEEDED"
    assert len(receipt.observations) == 12
    assert sum(item.state == "SUCCEEDED" for item in receipt.observations) == 10
    assert sum(item.state == "TIMED_OUT" for item in receipt.observations) == 2
    manifest = pool.manifest(wave)
    assert manifest.ref == receipt.manifest_ref
    assert [member.slot for member in manifest.members if member.attempts == 2] == [1, 7]
    assert [member.slot for member in manifest.members if member.observation.state == "TIMED_OUT"] == [5, 11]
    assert {member.family for member in arbiter_calls[0][1]} == {"codex", "kimi"}
    assert manifest.synthesis["summary"] == "shared validation protocol"
    assert len(manifest.synthesis["sources"]) >= 8
    for name in ("codex", "kimi"):
        assert (tmp_path / f"alive-{name}-5").exists()
        assert (tmp_path / f"retry-{name}-1").exists()
    Event().wait(0.7)
    assert not tuple(tmp_path.glob("late-*"))


def test_pool_returns_at_quorum_and_memory_guard_refuses_to_launch(tmp_path: Path) -> None:
    script = tmp_path / "simple.py"
    script.write_text(
        "import sys, time\nif sys.stdin.read() == 'slow': time.sleep(30)\nprint('proposal')\n", encoding="utf-8",
    )
    backend = ExecBackend(BackendRegistry({"custom": BackendSpec((sys.executable, str(script)), "custom")}))
    claim = _claim()
    low_ram = WorkerPool(backend, memory_floor_bytes=100, worker_memory_bytes=100, available_memory=lambda: 199)
    blocked = low_ram.dispatch(d.WaveOrder("blocked", (_agent("custom", "fast", claim, timeout=0.06),), 1),
                               d.ActionKey("low-ram"))
    assert low_ram.wait(blocked, 2).state == "FAILED"
    assert low_ram.manifest(blocked).members[0].attempts == 0

    pool = WorkerPool(backend, available_memory=lambda: 2 * 1024**3)
    start = monotonic()
    wave = pool.dispatch(d.WaveOrder("early", (_agent("custom", "fast", claim),
                                               _agent("custom", "slow", claim, timeout=5)), 1), d.ActionKey("fast"))
    receipt = pool.wait(wave, 3)
    assert receipt.state == "SUCCEEDED" and monotonic() - start < 3
    assert [item.state for item in receipt.observations] == ["SUCCEEDED", "CANCELLED"]
    assert pool.manifest(wave).synthesis["families"] == {"custom": 1}


def test_provider_concurrency_is_bounded_across_waves() -> None:
    class ObservedAgent:
        def __init__(self) -> None:
            self.lock = Lock()
            self.active = Counter()
            self.peak = Counter()
            self.running = {}

        def capabilities(self) -> d.AgentCapabilities:
            return d.AgentCapabilities(("x", "y"))

        def invoke(self, request: d.AgentInvocation, key: d.ActionKey) -> d.AgentObservation:
            ref = d.AgentInvocationRef(key.action_id)
            provider = request.provider
            with self.lock:
                self.active[provider] += 1
                self.peak[provider] = max(self.peak[provider], self.active[provider])
                self.running[ref] = provider, monotonic() + 0.1
            return d.AgentObservation(ref, "RUNNING")

        def observe(self, ref: d.AgentInvocationRef) -> d.AgentObservation:
            with self.lock:
                provider, deadline = self.running[ref]
                if monotonic() < deadline:
                    return d.AgentObservation(ref, "RUNNING")
                del self.running[ref]
                self.active[provider] -= 1
                return d.AgentObservation(ref, "SUCCEEDED", {"proposal": provider})

        def cancel(self, ref: d.AgentInvocationRef, claim: d.ClaimToken) -> d.CancelReceipt:
            with self.lock:
                provider, _ = self.running.pop(ref)
                self.active[provider] -= 1
            return d.CancelReceipt(True, True, True)

    backend = ObservedAgent()
    pool = WorkerPool(backend, provider_limits={"x": 1, "y": 2}, available_memory=lambda: 2 * 1024**3)
    claim = _claim()
    orders = [d.WaveOrder(name, tuple(_agent(provider, name, claim) for provider in ("x", "y", "x", "y")), 4)
              for name in ("left", "right")]
    refs = [pool.dispatch(order, d.ActionKey(order.wave_id)) for order in orders]
    assert all(pool.wait(ref, 4).state == "SUCCEEDED" for ref in refs)
    assert backend.peak == {"x": 1, "y": 2}


def test_worker_pool_standalone_entrypoint(tmp_path: Path) -> None:
    registry = tmp_path / "cli.yaml"
    registry.write_text(yaml.safe_dump({"backends": {"test": {
        "command": [sys.executable, "-c", "import sys; print(sys.stdin.read())"],
    }}}), encoding="utf-8")
    # This fixture checks the CLI round trip. Leave startup headroom on shared CI hosts.
    order = d.WaveOrder("standalone", (_agent("test", "cli proposal", _claim(), timeout=12),), 1)
    completed = subprocess.run(
        [sys.executable, "-m", "looplab.adapters.agents.worker_pool", "--registry", str(registry)],
        input=d.canonical_json(order), capture_output=True, timeout=25, check=True,
    )
    assert completed.stderr == b""
    response = json.loads(completed.stdout)
    assert response["receipt"]["state"] == "SUCCEEDED"
    assert response["manifest"]["synthesis"]["proposals"][0]["output"]["text"].strip() == "cli proposal"


def test_agent_cannot_run_before_pid_commit(tmp_path, monkeypatch):
    import sqlite3

    marker = tmp_path / "started"
    registry = BackendRegistry({"cli": BackendSpec(("touch", str(marker)), "fixture")})
    path = tmp_path / "agents.sqlite"
    backend = ExecBackend(registry, state_path=path)
    request = _agent("cli", "test", _claim())
    key = d.ActionKey("gated")

    def fail(*_):
        raise sqlite3.OperationalError("commit failed")

    monkeypatch.setattr(backend, "_record_spawn", fail)
    ref = backend.invoke(request, key).ref
    assert backend.wait(ref, 5).state == "FAILED" and not marker.exists()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE invocations SET receipt=NULL, pid=NULL, started=NULL")
    restarted = ExecBackend(registry, state_path=path)
    assert restarted.reconcile(ref).state == "UNKNOWN"
    assert not restarted.cancel(ref, request.claim).termination_confirmed
