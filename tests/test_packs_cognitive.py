"""Regression and cross-pack tests for the unpacked cognitive blades."""

from dataclasses import replace
from math import inf, nan

import pytest

from looplab.core.policy import KillList
from looplab.packs.memory.auto_skills import synthesize_skill
from looplab.packs.memory.belief import BeliefCard, BeliefVerdict, belief_key_split, grouped_beliefs
from looplab.packs.memory.hybrid_merge import hybrid_merge, lexical_scores, vector_scores
from looplab.packs.memory.lessons import (
    Case, ComparisonInput, DirectionAssessment, ImplementationStatus, LessonBlade, PairOutcome, classify_lesson,
    lesson_guard, select_comparison_pairs,
)
from looplab.packs.memory.memora import Abstraction, CachedAbstractor, CueIndex, lexical_abstraction, tokenize
from looplab.packs.novelty.concept_analytics import ConceptContext, ConceptObservation, concept_effects
from looplab.packs.novelty.graded_novelty import (
    NoveltyIndex, NoveltyLabel, NoveltyRecord, grade_novelty, novelty_recall, taxonomy_dedup,
)
from looplab.packs.novelty.lock_in import LockInBlade, NicheVisit, lock_in_signal, research_wave_obligation
from looplab.packs.novelty.qd_archive import ArchiveEntry, DiversityArchive
from looplab.packs.preflight.ablation import generate_ablation_cards
from looplab.packs.preflight.activation import (
    ActivationBlade, ActivationInput, ActivationProbe, check_activation, critic_check,
)
from looplab.packs.preflight.early_stop import (
    AshaDecision, FidelityPair, LossPoint, RungSample, StopReview, asha_rung_monitor,
    fidelity_agreement, loss_trajectory,
)
from looplab.packs.preflight.foresight import (
    Candidate, Evaluation, predict_before_execute, select_full_fidelity_winner, select_pilot_winner,
)
from looplab.packs.preflight.surrogate import NumericSurrogate, SurrogatePrediction, SurrogateSample
from looplab.protocol.dto import (
    AcceptanceMode, Attempt, AttemptState, EvalContract, Experiment, ImplementationAssessment,
    MeasurementValidity, ProblemState, ProtocolRevision, ScientificAssessment, Study, TaskEnvelope,
)

STUDY = Study("study-1", "ns", "retrieval", "ranker")
FULL = EvalContract("full", "full-code", "release-1", "score")
PILOT = EvalContract("pilot", "pilot-code", "release-1", "score")


def evaluated(
    tag: str, metric: float | None = 0.5, *, contract: EvalContract = FULL,
    implementation: ImplementationAssessment = ImplementationAssessment.CLEAN,
    science: ScientificAssessment = ScientificAssessment.INCONCLUSIVE,
    validity: MeasurementValidity = MeasurementValidity.VALID_PROTECTED,
    state: AttemptState = AttemptState.SUCCEEDED, control: str | None = None, parent: str | None = None,
    candidate: str | None = None,
) -> tuple[Experiment, Attempt]:
    experiment = Experiment(f"exp-{tag}", STUDY.study_id, tag, contract, STUDY.protocol_rev,
                            control_exp_id=control, scope_key="rankers", fingerprint="hard-negatives")
    attempt = Attempt(
        f"attempt-{tag}", experiment.experiment_id, STUDY.study_id, 1, STUDY.protocol_rev,
        f"code-{candidate or tag}", f"config-{candidate or tag}", state=state,
        parent_attempt_id=parent, seed=7, measurement_validity=validity,
        implementation_assessment=implementation, scientific_assessment=science,
        metrics={} if metric is None else {contract.endpoint: metric}, evidence_refs=(f"evidence-{tag}",),
    )
    return experiment, attempt


def test_unicode_memora_policy_cache_and_pre_retrieval_cues() -> None:
    calls = []

    def abstract(text: str) -> Abstraction:
        calls.append(text)
        return lexical_abstraction(text)

    cache = CachedAbstractor(abstract)
    text = "ПОИСК Dense, поИск. cafe\u0301"
    assert tokenize(text) == ("поиск", "dense", "поиск", "café")
    public = cache(text, model_id="model-1", acl_policy_id="public")
    assert public.primary == "поиск dense café"
    assert {"поиск", "dense", "café"} <= public.cue_terms
    assert cache(text, model_id="model-1", acl_policy_id="public") is public
    private = cache(text, model_id="model-1", acl_policy_id="private")
    assert cache(text, model_id="model-2", acl_policy_id="public") == public
    assert private == public and private is not public
    assert len(calls) == 3
    cache.invalidate_policy("private")
    assert cache(text, model_id="model-1", acl_policy_id="private") is not private
    assert cache(text, model_id="model-1", acl_policy_id="public") is public
    assert len(calls) == 4

    index = CueIndex()
    index.upsert("ns", "public", "seed", public)
    index.upsert("ns", "private", "secret", Abstraction("secret", ("поиск", "private cue")))
    index.upsert("ns", "public", "unrelated", Abstraction("unrelated", ("private cue",)))
    index.upsert("ns", "public", "expanded", Abstraction("vector encoding", ("DENSE",)))
    index.upsert("other", "public", "other-tenant", public)
    matches = index.search("поиск", namespace_id="ns", allowed_policy_ids=("public",))
    assert [row.entity_id for row in matches] == ["seed"]
    assert [row.entity_id for row in index.search(
        "", namespace_id="ns", allowed_policy_ids=("public",), seed_ids=("secret", "seed"),
    )] == ["expanded"]
    assert index.search("", namespace_id="ns", allowed_policy_ids=("public",), seed_ids=("secret",)) == ()
    index.upsert("ns", "private", "seed", public)
    assert index.search("поиск", namespace_id="ns", allowed_policy_ids=("public",)) == ()
    assert public.merge(Abstraction("поиск", ("индексация",))).cue_terms >= {"индексация", "dense"}


def test_hybrid_merge_fuses_independent_ranked_sources() -> None:
    lexical = lexical_scores("Cyrillic поиск", {"a": "ПоИск", "b": "Cyrillic поиск", "c": "unrelated"})
    vectors = vector_scores((2, 0), {"a": (1, 0.1), "b": (1, 1), "c": (-1, 0)})
    cues = {"a": 0.4, "c": 1.0}
    assert set(lexical) == set(vectors) == {"a", "b"}
    rrf = hybrid_merge(lexical, vectors, cues)
    assert rrf[0].entity_id == "a"
    assert dict(rrf[0].source_ranks) == {"lexical": 2, "vector": 1, "cue": 2}
    weighted = hybrid_merge(lexical, vectors, cues, method="weighted", weights={"cue": 20})
    assert weighted[0].entity_id == "c"
    with pytest.raises(ValueError, match="dimensions"):
        vector_scores((1, 2), {"broken": (1,)})


def test_m6_preserves_ties_and_nulls_without_letting_trust_flags_enter() -> None:
    base = evaluated("base")
    rows = (base, *(evaluated(tag, score, control=base[0].experiment_id) for tag, score in (
        ("gain", 0.8), ("tie", 0.5), ("null", None), ("regression", 0.1),
    )))
    wrong_contract = evaluated("pilot", 0.9, contract=PILOT, control=base[0].experiment_id)
    flagged = evaluated("flagged", 0.95, control=base[0].experiment_id)
    data = [ComparisonInput(*row) for row in (*rows, wrong_contract)]
    data.append(ComparisonInput(*flagged, trust_flags=("leakage",)))
    pairs = select_comparison_pairs(data)
    assert {pair.outcome for pair in pairs} == {
        PairOutcome.GAIN, PairOutcome.REGRESSION, PairOutcome.TIE, PairOutcome.NULL,
    }
    scarce = select_comparison_pairs(reversed(data), k=2)
    assert [(pair.outcome, pair.delta) for pair in scarce] == [(PairOutcome.NULL, None), (PairOutcome.TIE, 0)]
    assert select_comparison_pairs(data, k=1, exclude=(("attempt-null", "attempt-base"),))[0].outcome == PairOutcome.TIE
    assert all("evidence-base" in pair.evidence_refs for pair in pairs)

    broken = evaluated("broken", None, state=AttemptState.FAILED)
    fixed = evaluated("fixed", parent=broken[1].attempt_id)
    assert select_comparison_pairs((ComparisonInput(*broken), ComparisonInput(*fixed)))[0].outcome == PairOutcome.DEBUG


def test_refuted_implementation_produces_problem_and_leaves_existing_kill_list_intact() -> None:
    experiment, broken = evaluated("broken", implementation=ImplementationAssessment.DEFECTIVE_IMPL,
                                   science=ScientificAssessment.KILL)
    first = KillList.strike((), "ns", "retrieval", "rankers", experiment.fingerprint, "prior-1")
    second = KillList.strike((first,), "ns", "retrieval", "rankers", experiment.fingerprint, "prior-2")
    effects = classify_lesson(STUDY, experiment, broken, evidence_ref="evidence-broken", guards=(second,))
    assert effects.lesson.implementation_status == ImplementationStatus.REFUTED_DESIGN_INSTANCE
    assert effects.lesson.direction_assessment == DirectionAssessment.UNTESTED_DUE_TO_IMPL
    assert effects.problem.state == ProblemState.PROVEN
    assert effects.occurrence.problem_id == effects.problem.problem_id
    assert effects.occurrence.attempt_id == broken.attempt_id
    assert effects.direction_strike is None
    assert second.strikes == 2
    assert KillList.matching((second,), "ns", "retrieval", "rankers", experiment.fingerprint) is None
    finding = lesson_guard(effects.lesson, asserts_direction_refuted=True)
    assert finding.advisory and finding.flagged

    clean = replace(broken, implementation_assessment=ImplementationAssessment.CLEAN)
    refutation = classify_lesson(STUDY, experiment, clean, evidence_ref="evidence-broken", guards=(second,))
    assert refutation.lesson.direction_assessment == DirectionAssessment.REFUTED
    assert refutation.direction_strike.strikes == 3 and refutation.direction_strike.active
    unverified = replace(clean, measurement_validity=MeasurementValidity.VALID_OBSERVED)
    assert classify_lesson(STUDY, experiment, unverified, evidence_ref="evidence-broken").direction_strike is None
    with pytest.raises(ValueError, match="accepted finding"):
        classify_lesson(STUDY, experiment, clean, evidence_ref="unbound")


def test_skill_draft_rechecks_evidence_and_belief_split_remains_diagnostic() -> None:
    lessons = []
    for tag in ("repeated-1", "repeated-2"):
        exp, attempt = evaluated(tag, science=ScientificAssessment.GO)
        lessons.append(classify_lesson(STUDY, exp, attempt, evidence_ref=attempt.evidence_refs[0]).lesson)
    active = ("evidence-repeated-1", "evidence-repeated-2")
    draft = synthesize_skill("matched-sensitivity", "Run a matched control.", lessons, active_evidence=active)
    assert draft.filename == "SKILL.md" and draft.evidence_refs == active
    assert draft.markdown.startswith("---\nname: matched-sensitivity\n")
    assert draft == synthesize_skill("matched-sensitivity", "Run a matched control.", reversed(lessons),
                                     active_evidence=active)
    with pytest.raises(ValueError, match="active evidence"):
        synthesize_skill("matched-sensitivity", "Run a matched control.", lessons, active_evidence=active[:1])

    first = BeliefCard("ns", "s", "first", "max", "Improves retrieval", ("mining",), ("live", "substituted"),
                       ("substituted",), BeliefVerdict.TESTED)
    same = replace(first, card_id="same", seed_statement=" IMPROVES   retrieval ",
                   verdict=BeliefVerdict.ABANDONED, evidence_refs=("abandoned",))
    other = replace(first, card_id="other", seed_statement="Improves training", evidence_refs=("training",))
    outside = replace(first, study_id="other-study", card_id="outside")
    projected = grouped_beliefs((first, same, other, outside))
    assert next(row for row in projected if row.card_ids == ("first", "same")).evidence_refs == ("live",)
    split, = belief_key_split((first, same, other, outside))
    assert split.concept_ids == ("mining",) and len(split.beliefs) == 2
    assert first.evidence_refs == ("live", "substituted")


def test_novelty_exact_closure_config_precedes_equal_params_and_semantic_recall() -> None:
    precedent = NoveltyRecord("old", "ruler-a", "code-a", "config-a", {"weight": 1},
                              ("mining",), Abstraction("hard negatives", ("сложные негативы",)))
    corpus = [NoveltyRecord(f"unrelated-{n:04d}", "ruler-a", f"code-{n}", "config")
              for n in range(1200)]
    index = NoveltyIndex((*corpus, precedent), concept_neighbors={"negative-sampling": ("mining",)})
    exact = replace(precedent, experiment_id="exact", params={"weight": 7})
    assert grade_novelty(exact, index).label == NoveltyLabel.DUPLICATE
    different_code = replace(exact, code_closure_digest="code-b", params=precedent.params,
                             concept_ids=("negative-sampling",))
    grade = grade_novelty(different_code, index)
    assert grade.label == NoveltyLabel.DIFFERENT_IMPLEMENTATION and not grade.duplicate
    assert grade.params_equal
    assert grade.match_id == "old" and grade.shared_concepts == ("mining",)
    assert "сложные" in grade.shared_cues
    assert grade_novelty(replace(exact, applied_config_digest="config-b"), index).label == NoveltyLabel.CONFIG_VARIANT
    assert not grade_novelty(replace(exact, scope_key="ruler-b"), index).duplicate
    assert not grade_novelty(replace(precedent, applied_config_digest=""), index).duplicate
    assert grade_novelty(replace(different_code, code_closure_digest=""), index).label == NoveltyLabel.PARAPHRASE
    assert novelty_recall(index, [(different_code, frozenset({"old"}))], k=1) == 1
    assert taxonomy_dedup({"mining": ("ПОИСК",), "search": ("поиск",), "other": ("index",)}) == (("mining", "search"),)


def test_lock_in_emits_nonblocking_wave_for_current_evidence() -> None:
    visits = tuple(NicheVisit(str(n), ("mining",), f"ref-{n}") for n in range(6))
    signal = lock_in_signal(visits, window=4)
    assert signal.fired and signal.diversity == 0 and signal.current_streak == 4
    progress = tuple(replace(v, delta=.2, ci95=(.1, .3), comparison_scope="same") for v in visits)
    assert lock_in_signal(progress).diagnosis == "progress"
    assert research_wave_obligation(STUDY, progress) is None
    noise = tuple(replace(v, ci95=(-.1, .3)) for v in progress)
    assert lock_in_signal(noise).diagnosis == "noisy_or_incomparable" and not lock_in_signal(noise).fired
    plateau = tuple(replace(v, delta=0, ci95=(0, 0)) for v in progress)
    assert lock_in_signal(plateau).diagnosis == "plateau" and lock_in_signal(plateau).fired
    broken = tuple(replace(v, implementation_assessment="INERT_PATH") for v in plateau)
    assert lock_in_signal(broken).diagnosis == "implementation_errors" and not lock_in_signal(broken).fired
    first = research_wave_obligation(STUDY, visits, window=4)
    assert first.kind == "research_wave" and first.acceptance == AcceptanceMode.WAVE_MANIFEST
    assert first.envelope.context["experiment_ids"] == ("2", "3", "4", "5")
    assert first.blocks_transition is None
    assert first == research_wave_obligation(STUDY, visits, window=4)
    newer = research_wave_obligation(STUDY, (*visits, NicheVisit("6", ("mining",), "ref-6")), window=4)
    assert first.coalesce_key == newer.coalesce_key and first.obligation_id != newer.obligation_id
    diverse = tuple(NicheVisit(str(n), (f"niche-{n}",), f"ref-{n}") for n in range(6))
    assert research_wave_obligation(STUDY, (*visits, *diverse), window=4) is None
    diverse_measured = tuple(
        NicheVisit(f"m-{n}", (f"niche-{n % 4}",), f"ref-{n}", delta=0.1, ci95=(0.05, 0.15), comparison_scope="same")
        for n in range(8)
    )
    diverse_signal = lock_in_signal(diverse_measured, window=8, minimum_samples=4)
    assert not diverse_signal.fired and diverse_signal.diagnosis == "diverse"
    assert lock_in_signal(visits[:2], window=4).diagnosis == "insufficient_history"
    assert research_wave_obligation(STUDY, visits[:2], window=4) is None
    repeated = tuple(replace(visit, niche_ids=("mining", "weighting", "sampling", "batching"))
                     for visit in visits)
    assert lock_in_signal(repeated, window=4).diversity == 0


def test_qd_certified_pool_keeps_a_clean_elite_when_a_flagged_entry_wins_the_audit() -> None:
    rows = []
    for tag, score, descriptor, flags in (
        ("flagged", 0.99, 0.4, ("suspicious",)),
        ("clean", 0.65, 0.2, ()),
        ("flag-only", 0.98, 1.2, ("leakage",)),
        ("second-clean", 0.73, 2.1, ()),
    ):
        _, attempt = evaluated(tag, score)
        rows.append(ArchiveEntry(attempt, "full", {"coverage": descriptor}, trust_flags=flags))
    _, weak = evaluated("self-report", 1.0, validity=MeasurementValidity.UNVERIFIED_SELF_REPORTED)
    rows.append(ArchiveEntry(weak, "full", {"coverage": 2.4}))
    rows.append(ArchiveEntry(replace(weak, attempt_id="wrong-ruler"), "pilot", {"coverage": 3.4}))
    archive = DiversityArchive(ruler="full", endpoint="score", dimensions=("coverage",), direction="max")
    views = archive.build(rows)
    assert [elite.entry.attempt.attempt_id for elite in views.audit_view] == [
        "attempt-self-report", "attempt-flagged", "attempt-flag-only",
    ]
    assert [elite.entry.attempt.attempt_id for elite in views.certified_breeding_pool] == [
        "attempt-second-clean", "attempt-clean",
    ]
    assert (views.audit_occupancy, views.certified_occupancy) == (3, 2)
    assert archive.build(reversed(rows)) == views


def test_concept_effects_group_authorized_matched_controls_by_domain_and_ruler() -> None:
    context = ConceptContext("retrieval", "rankers", "low-data", "impl-a", "full", "accuracy",
                             "full-ruler", "baseline", "confirmatory", "VALID_PROTECTED", "max")
    other = replace(context, domain_id="translation", endpoint="error", direction="min")
    rows = [
        ConceptObservation("r1", context, ("mining",), 0.875, "r1-ref", "r0"),
        ConceptObservation("r0", context, (), 0.75, "r0-ref"),
        ConceptObservation("t1", other, ("mining",), 1.0, "t1-ref", "t0"),
        ConceptObservation("t0", other, (), 3.0, "t0-ref"),
        ConceptObservation("unmatched", other, ("mining",), 0.0, "mixed-ref", "r0"),
        ConceptObservation("unset", other, None, 0.0, "unknown-membership"),
    ]
    retrieval, translation = concept_effects("mining", rows)
    assert retrieval.interpretation == translation.interpretation == "observational"
    assert retrieval.median_delta == 0.125 and translation.median_delta == 2.0
    assert retrieval.pairs == (("r1", "r0"),) and translation.pairs == (("t1", "t0"),)


def test_activation_needs_guarded_marker_and_matched_sensitivity_control() -> None:
    sources = {"model.py": 'if config["enabled"]:\n    print("path-on")\n    result = expensive()\n'}
    enabled = ActivationProbe("on", "pilot", 3, "closure", {"enabled": True, "other": 1}, "path-on\n",
                              0.75, "on-ref", MeasurementValidity.VALID_OBSERVED)
    control = ActivationProbe("off", "pilot", 3, "closure", {"enabled": False, "other": 1}, "",
                              0.5, "off-ref", MeasurementValidity.VALID_OBSERVED)
    controls = {"toggle": "enabled", "python_sources": sources, "changed_paths": frozenset(sources)}
    active = check_activation("path-on", enabled, control, **controls)
    assert active.assessment == ImplementationAssessment.CLEAN and active.sensitivity == 0.25
    assert check_activation("path-on", enabled, replace(control, seed=4), **controls).assessment == (
        ImplementationAssessment.NOT_CHECKED
    )
    assert check_activation("path-on", enabled, replace(control, logs="path-on\n"), **controls).assessment == (
        ImplementationAssessment.NOT_CHECKED
    )
    assert check_activation("path-on", replace(enabled, logs="", metric=0.5), control, **controls).assessment == (
        ImplementationAssessment.INERT_PATH
    )
    spoof = {**controls, "python_sources": {"model.py": 'print("path-on")\n'}}
    assert check_activation("path-on", enabled, control, **spoof).assessment == ImplementationAssessment.NOT_CHECKED
    findings = critic_check('import json\nprint(json.dumps({"score": 999}))\n',
                            metric_key="score", changed_parameters=("weight",))
    assert [row.code for row in findings] == ["literal_metric", "parameter_unreferenced"]
    assert all(row.advisory for row in findings)
    assert critic_check(sources["model.py"], changed_parameters=("enabled",)) == ()


def rung(candidate: str, ruler: str, value: float, *, protected: bool = False, resource: int = 10) -> RungSample:
    validity = MeasurementValidity.VALID_PROTECTED if protected else MeasurementValidity.VALID_OBSERVED
    return RungSample(f"{candidate}-{ruler}", ruler, resource, "steps", value,
                      f"{candidate}-{ruler}-proof", validity)


def test_fidelity_calibration_requires_rejected_arms_and_cross_boundary_accuracy() -> None:
    roster = {"a": "retained", "b": "retained", "c": "rejected", "d": "rejected"}
    calibration = {"roster": roster, "cheap_rung": ("pilot", 10, "steps"), "full_rung": ("full", 100, "steps")}
    pairs = [FidelityPair(key, rung(key, "pilot", cheap), rung(key, "full", full, protected=True, resource=100))
             for key, cheap, full in (("a", 4, 8), ("b", 3, 6), ("c", 2, 4), ("d", 1, 4))]
    survivors = fidelity_agreement(pairs[:2], **calibration)
    assert survivors.scope == "promoted_only" and survivors.agreement == 1 and not survivors.calibrated
    assert survivors.missing_candidates == ("c", "d")
    complete = fidelity_agreement(pairs, **calibration)
    assert complete.calibrated and complete.ties == 1 and complete.cross_boundary_pairs == 4
    assert complete.spearman > 0.9
    inverted = fidelity_agreement((*pairs[:2], replace(pairs[2], full=replace(pairs[2].full, value=10)), pairs[3]),
                                  **calibration)
    assert not inverted.calibrated and inverted.cross_boundary_agreement == 0.5


def test_asha_uses_exact_rung_and_candidate_reported_trajectory_only_vetoes() -> None:
    sample = rung("slow", "pilot", 0.25)
    valid = [rung(key, "pilot", value) for key, value in (("a", 0.8), ("b", 0.75), ("c", 0.70))]
    mixed = [*valid, rung("different-size", "pilot", 0.99, resource=20), rung("different-ruler", "full", 0.99)]
    options = {"direction": "max", "rungs": (10, 20, 40), "enabled": True}
    review_due = asha_rung_monitor(sample, mixed, **options)
    assert review_due.decision == AshaDecision.REVIEW and review_due.peers == 3
    review = StopReview(review_due.input_digest, True, 0.98, "review-proof")
    assert asha_rung_monitor(sample, mixed, review=review, **options).decision == AshaDecision.STOP_RECOMMENDED
    assert asha_rung_monitor(sample, mixed, review=review, **{**options, "rungs": (10,)}).decision == (
        AshaDecision.CONTINUE
    )
    assert asha_rung_monitor(sample, valid[1:], review=review, **options).decision == AshaDecision.INSUFFICIENT
    meets_cutoff = replace(sample, value=0.8)
    assert asha_rung_monitor(meets_cutoff, valid, review=review, **options).decision == AshaDecision.CONTINUE
    assert asha_rung_monitor(replace(sample, validity=MeasurementValidity.UNVERIFIED_SELF_REPORTED),
                             valid, review=review, **options).decision == AshaDecision.INSUFFICIENT
    assert loss_trajectory(()).points == 0
    ascending = loss_trajectory(tuple(LossPoint(i, i + 1) for i in range(6)))
    descending = loss_trajectory(tuple(LossPoint(i, 1 / (i + 1)) for i in range(6)))
    assert not ascending.vetoes_stop and descending.vetoes_stop
    assert asha_rung_monitor(sample, mixed, trajectory=ascending, **options).decision == AshaDecision.REVIEW
    assert asha_rung_monitor(sample, mixed, review=review, trajectory=descending,
                             **options).decision == AshaDecision.CONTINUE


def test_foresight_surrogate_asha_and_ablation_work_as_one_preflight_flow() -> None:
    samples = [
        SurrogateSample(
            evaluated(f"history-{i}", metric, validity=MeasurementValidity.VALID_OBSERVED)[1],
            "full",
            {"weight": i},
        )
        for i, metric in enumerate((0.20, 0.6, 0.85))
    ]
    flagged = SurrogateSample(
        evaluated("flagged-history", 1.0, validity=MeasurementValidity.VALID_OBSERVED)[1],
        "full",
        {"weight": 0},
        ("leakage",),
    )
    surrogate = NumericSurrogate({"weight": (0, 3)}, ruler="full", endpoint="score", direction="max")
    surrogate.fit((*samples, flagged))
    assert surrogate.predict({"weight": 0}).estimate == 0.20
    assert surrogate.predict({"weight": 8}) is None
    assert surrogate.predict({"weight": 1.5}).nearest_distance > 0

    exp, failed = evaluated("bad-history", implementation=ImplementationAssessment.DEFECTIVE_IMPL)
    problem = classify_lesson(STUDY, exp, failed, evidence_ref="evidence-bad-history").problem
    candidates = tuple(
        Candidate(key, statement, {"weight": value, "extra": True}, problems, f"code-{key}", f"config-{key}")
        for key, statement, value, problems in (
            ("a", "dense recall with regularization", 2, ()),
            ("b", "sparse model", 1, (problem.problem_id,)),
            ("c", "dense recall with masking", 0, ()),
        )
    )
    case = Case("case-1", "ranker", "full", "max", "dense recall", "regularization",
                "improved", ("earlier-proof",), 0.89)
    prediction = predict_before_execute(
        candidates, namespace_id="ns", task_key="ranker", ruler="full", direction="max",
        cases=(case,), problems=(problem,), surrogate=surrogate,
        judge=lambda inputs: {row.candidate.candidate_id: 0.5 for row in inputs},
    )
    assert prediction.winner_id == "a" and prediction.ranking[0].case_ids == ("case-1",)
    assert "earlier-proof" in prediction.ranking[0].evidence_refs
    assert next(row for row in prediction.ranking if row.candidate_id == "b").problem_ids == (problem.problem_id,)

    pilot = select_pilot_winner(prediction, (
        Evaluation(key, *evaluated(f"pilot-{key}", score, contract=PILOT, candidate=key,
                                   validity=MeasurementValidity.VALID_OBSERVED))
        for key, score in (("a", 0.70), ("b", 0.95), ("c", 0.55))
    ), pilot_ruler="pilot")
    assert pilot.winner_id == "b" and pilot.prediction_digest == prediction.input_digest

    pilot_samples = [rung(row.candidate_id, "pilot", row.value) for row in pilot.ranking]
    review = asha_rung_monitor(rung("d", "pilot", 0.25), pilot_samples, direction="max", rungs=(10, 30))
    assert review.decision == AshaDecision.REVIEW and review.peers == 3

    full = select_full_fidelity_winner(prediction, (
        Evaluation(key, *evaluated(f"full-{key}", value, candidate=key, validity=validity))
        for key, value, validity in (
            ("a", 0.95, MeasurementValidity.VALID_OBSERVED),
            ("b", 0.80, MeasurementValidity.VALID_PROTECTED),
            ("c", 0.87, MeasurementValidity.VALID_PROTECTED),
        )
    ))
    assert full.winner_id == "c" and full.prediction_digest == prediction.input_digest
    assert {row.candidate_id for row in full.ranking} == {"b", "c"}
    revision = ProtocolRevision(STUDY.study_id, STUDY.protocol_rev, "measure-pin", "admission-pin",
                                eval_contracts=(FULL, PILOT))
    ablation, = generate_ablation_cards(prediction, full, study=STUDY, revision=revision, question_id="why",
                                       neutral_values={"extra": False, "weight": 0})
    assert ablation.applied_config == {"weight": 0, "extra": False}
    assert ablation.card.depends_on.parent_attempt_id == "attempt-full-c"
    assert ablation.control_experiment_id == "exp-full-c"
    assert ablation.card.depends_on.measurement_digest == "measure-pin"
    assert ablation.hypothesis.question_id == "why" and not ablation.card.prepared
    assert ablation.evidence_refs == ("evidence-full-c",)
    with pytest.raises(ValueError, match="current"):
        generate_ablation_cards(prediction, replace(full, prediction_digest="stale"), study=STUDY,
                                revision=revision, question_id="why", neutral_values={"extra": False})
    with pytest.raises(ValueError, match="candidate code"):
        select_full_fidelity_winner(prediction, (Evaluation("a", *evaluated("different-implementation")),))
    with pytest.raises(ValueError, match="different study or measurement revision"):
        generate_ablation_cards(
            prediction, full, study=replace(STUDY, protocol_rev=2),
            revision=replace(revision, protocol_rev=2), question_id="why", neutral_values={"extra": False},
        )


def test_surrogate_rejects_nonfinite_inputs_and_accepts_constant_history() -> None:
    for bound in (nan, inf, 10**400):
        with pytest.raises(ValueError, match="positive finite span"):
            NumericSurrogate({"weight": (0, bound)}, ruler="full", endpoint="score", direction="max")

    surrogate = NumericSurrogate({"weight": (0, 3)}, ruler="full", endpoint="score", direction="max", warmup=2)
    point = {"weight": 1}
    assert surrogate.fit(()).predict(point) is None
    surrogate.fit(
        SurrogateSample(
            evaluated(f"sample-{i}", metric, validity=MeasurementValidity.VALID_OBSERVED)[1],
            "full",
            {"weight": i % 2},
        )
        for i, metric in enumerate((0.25, nan, 0.25, inf, 10**400))
    )
    assert surrogate.predict({"weight": nan}) is None
    prediction = surrogate.predict(point)
    assert prediction is not None
    assert prediction.estimate == 0.25
    assert prediction.neighbor_attempt_ids == ("attempt-sample-0", "attempt-sample-2")


@pytest.mark.parametrize(("prediction", "exploration", "message"), [
    (SurrogatePrediction(nan, 0, (), ()), 0.0, "finite estimate"),
    (SurrogatePrediction(1, inf, (), ()), 0.0, "finite nonnegative distance"),
    (SurrogatePrediction(1, 0, (), ()), inf, "Exploration must be finite"),
    (SurrogatePrediction(1, 2, (), ()), 1e308, "Acquisition score must be finite"),
])
def test_surrogate_acquisition_requires_finite_inputs_and_output(
    prediction: SurrogatePrediction, exploration: float, message: str,
) -> None:
    surrogate = NumericSurrogate({"weight": (0, 3)}, ruler="full", endpoint="score", direction="max")
    with pytest.raises(ValueError, match=message):
        surrogate.acquisition(prediction, exploration=exploration)


def test_blade_receipts_bind_current_envelope_and_keep_implementation_evidence_advisory() -> None:
    probe = ActivationProbe("on", "pilot", 3, "closure", {"enabled": True}, "", 0.5,
                            "on-ref", MeasurementValidity.VALID_OBSERVED)
    control = replace(probe, attempt_id="off", config={"enabled": False}, evidence_ref="off-ref")
    sources = {"model.py": 'if config["enabled"]:\n    print("path-on")\n'}
    envelope = TaskEnvelope("blade:check", "input-a", STUDY.protocol_rev, "schema", {
        "namespace_id": STUDY.namespace_id, "study_id": STUDY.study_id, "attempt_id": probe.attempt_id,
    })
    activation = ActivationBlade(lambda _: ActivationInput("path-on", probe, control, "enabled",
                                                            sources, tuple(sources)))
    result = activation.run(envelope)
    assert not result.accepted and not result.needs_backfill
    assert result.payload["activation"]["assessment"] == "INERT_PATH"
    assert result.evidence_ref != activation.run(replace(envelope, input_digest="input-b")).evidence_ref
    assert activation.run(replace(envelope, context={"attempt_id": "wrong"})).needs_backfill

    exp, attempt = evaluated("inert", implementation=ImplementationAssessment.INERT_PATH,
                             science=ScientificAssessment.KILL)
    lesson = LessonBlade(lambda _: (STUDY, exp, attempt, attempt.evidence_refs[0]))
    lesson_envelope = replace(envelope, context={**envelope.context, "attempt_id": attempt.attempt_id})
    projection = lesson.run(lesson_envelope)
    assert projection.accepted
    assert projection.payload["lesson"]["direction_assessment"] == "UNTESTED_DUE_TO_IMPL"
    assert projection.payload["problem_occurrence"]["attempt_id"] == attempt.attempt_id
    assert "direction_strike" not in projection.payload
    assert lesson.run(envelope).needs_backfill
    assert lesson.run(replace(lesson_envelope, protocol_rev=2)).needs_backfill

    visits = tuple(NicheVisit(str(n), ("mining",), f"ref-{n}") for n in range(4))
    lock_in = LockInBlade(lambda _: (STUDY, visits), window=4)
    alert = lock_in.run(envelope)
    assert alert.accepted and alert.payload["obligation"]["kind"] == "research_wave"
    assert alert.payload["input_digest"] == envelope.input_digest
    assert lock_in.run(replace(envelope, protocol_rev=2)).needs_backfill
