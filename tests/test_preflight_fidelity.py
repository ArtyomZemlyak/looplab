"""Regression tests for cross-fidelity agreement and protected measurements.

The tests use only the standard library and remain active under python -O.
"""

from __future__ import annotations

import ast
import json
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from sys import float_info
from unittest import TestCase
from unittest.mock import Mock

from looplab.packs.preflight import (
    PACK_ID,
    FidelityPair,
    FidelityReport,
    NumericSurrogate,
    SurrogatePrediction,
    SurrogateSample,
    YardstickStatus,
    build_fidelity_pairs,
    evaluate_yardstick_fidelity,
)
from looplab.protocol.dto import (
    Attempt,
    AttemptState,
    FrozenDTO,
    ImplementationAssessment,
    MeasurementValidity,
    ScientificAssessment,
    canonical_json,
    to_wire,
)


def _attempt(
    attempt_id: str,
    value: object = 1.0,
    *,
    endpoint: str = "score",
    validity: MeasurementValidity = MeasurementValidity.VALID_OBSERVED,
    **overrides: object,
) -> Attempt:
    """Provide the Attempt fields consumed by both preflight modules."""
    scientific = next(item for item in ScientificAssessment if item != ScientificAssessment.RETRACTED)
    fields = {
        "attempt_id": attempt_id,
        "state": AttemptState.SUCCEEDED,
        "implementation_assessment": ImplementationAssessment.CLEAN,
        "scientific_assessment": scientific,
        "measurement_validity": validity,
        "metrics": {endpoint: value},
        "evidence_refs": (f"evidence:{attempt_id}",),
    }
    fields.update(overrides)
    return Mock(spec=Attempt, **fields)


def _row(
    prefix: str = "a",
    *,
    endpoint: str = "score",
) -> tuple[Attempt, Attempt, Attempt, Attempt]:
    return (
        _attempt(f"{prefix}-proxy", 12.0, endpoint=endpoint),
        _attempt(f"{prefix}-proxy-control", 10.0, endpoint=endpoint),
        _attempt(f"{prefix}-target", 108.0, endpoint=endpoint),
        _attempt(f"{prefix}-target-control", 100.0, endpoint=endpoint),
    )


def _pairs(
    proxy: tuple[float, ...],
    target: tuple[float, ...],
) -> tuple[FidelityPair, ...]:
    return tuple(
        FidelityPair(endpoint="score", proxy_delta=x, target_delta=y)
        for x, y in zip(proxy, target, strict=True)
    )


def _surrogate(**options: object) -> NumericSurrogate:
    return NumericSurrogate(
        {"x": (0.0, 1.0)},
        ruler="primary",
        endpoint="score",
        direction="max",
        warmup=1,
        **options,
    )


def _sample(
    attempt_id: str,
    value: object,
    x: float,
    *,
    validity: MeasurementValidity = MeasurementValidity.VALID_OBSERVED,
    **overrides: object,
) -> SurrogateSample:
    return SurrogateSample(
        attempt=_attempt(attempt_id, value, validity=validity, **overrides),
        ruler="primary",
        params={"x": x},
    )


class FidelityPairTests(TestCase):
    def test_each_measurement_uses_its_own_control(self) -> None:
        pairs = build_fidelity_pairs([_row()], endpoint="score")
        self.assertEqual(len(pairs), 1)
        pair = pairs[0]
        self.assertEqual(pair.proxy_delta, 2.0)
        self.assertEqual(pair.target_delta, 8.0)
        self.assertEqual(pair.endpoint, "score")
        self.assertEqual(pair.direction, "max")
        self.assertEqual(pair.proxy_attempt_id, "a-proxy")
        self.assertEqual(pair.target_attempt_id, "a-target")
        self.assertEqual(pair.proxy_control_id, "a-proxy-control")
        self.assertEqual(pair.target_control_id, "a-target-control")

    def test_min_direction_turns_latency_reduction_into_improvement(self) -> None:
        row = (
            _attempt("p", 8.0, endpoint="p95_ms"),
            _attempt("pc", 10.0, endpoint="p95_ms"),
            _attempt("t", 17.0, endpoint="p95_ms"),
            _attempt("tc", 20.0, endpoint="p95_ms"),
        )
        pairs = build_fidelity_pairs([row], endpoint="p95_ms", direction="min")
        self.assertEqual(pairs[0].proxy_delta, 2.0)
        self.assertEqual(pairs[0].target_delta, 3.0)
        self.assertEqual(pairs[0].direction, "min")

    def test_min_direction_turns_latency_increase_into_regression(self) -> None:
        pairs = build_fidelity_pairs([_row(endpoint="p95_ms")], endpoint="p95_ms", direction="min")
        self.assertEqual(pairs[0].proxy_delta, -2.0)
        self.assertEqual(pairs[0].target_delta, -8.0)

    def test_only_requested_endpoint_is_used(self) -> None:
        row = (
            _attempt("p", metrics={"score": 5.0, "other": -100.0}),
            _attempt("pc", metrics={"score": 4.0, "other": 100.0}),
            _attempt("t", metrics={"score": 8.0, "other": 0.0}),
            _attempt("tc", metrics={"score": 6.0, "other": 99.0}),
        )
        pairs = build_fidelity_pairs([row], endpoint="score")
        self.assertEqual((pairs[0].proxy_delta, pairs[0].target_delta), (1.0, 2.0))
        self.assertEqual(build_fidelity_pairs([row], endpoint="missing"), ())

    def test_unusable_measurement_excludes_whole_row(self) -> None:
        unclean = next(item for item in ImplementationAssessment if item != ImplementationAssessment.CLEAN)
        changes = (
            {"state": AttemptState.FAILED},
            {"state": AttemptState.RUNNING},
            {"state": AttemptState.REUSED},
            {"implementation_assessment": unclean},
            {"scientific_assessment": ScientificAssessment.RETRACTED},
            {"measurement_validity": None},
            {"metrics": {}},
        )
        for position in range(4):
            for change in changes:
                with self.subTest(position=position, change=change):
                    row = list(_row())
                    row[position] = _attempt("invalid", **change)
                    self.assertEqual(build_fidelity_pairs([tuple(row)], endpoint="score"), ())

    def test_non_numeric_and_nonfinite_metrics_are_excluded(self) -> None:
        invalid = (True, False, None, "1.0", float("nan"), float("inf"), -float("inf"), 10**400)
        for position in range(4):
            for value in invalid:
                with self.subTest(position=position, value=value):
                    row = list(_row())
                    row[position] = _attempt("invalid", value)
                    self.assertEqual(build_fidelity_pairs([tuple(row)], endpoint="score"), ())

    def test_nonfinite_difference_is_excluded(self) -> None:
        row = list(_row())
        row[0] = _attempt("large", float_info.max)
        row[1] = _attempt("small", -float_info.max)
        self.assertEqual(build_fidelity_pairs([tuple(row)], endpoint="score"), ())

    def test_protected_measurements_require_explicit_permission_in_every_role(self) -> None:
        for position in range(4):
            with self.subTest(position=position):
                row = list(_row())
                row[position] = _attempt("protected", validity=MeasurementValidity.VALID_PROTECTED)
                rows = [tuple(row)]
                self.assertEqual(build_fidelity_pairs(rows, endpoint="score"), ())
                self.assertEqual(build_fidelity_pairs(rows, endpoint="score", allow_protected=False), ())
                allowed = build_fidelity_pairs(rows, endpoint="score", allow_protected=True)
                self.assertEqual(len(allowed), 1)

    def test_protected_permission_does_not_override_other_filters(self) -> None:
        row = list(_row())
        row[0] = _attempt(
            "protected",
            validity=MeasurementValidity.VALID_PROTECTED,
            state=AttemptState.FAILED,
        )
        pairs = build_fidelity_pairs([tuple(row)], endpoint="score", allow_protected=True)
        self.assertEqual(pairs, ())

    def test_invalid_validity_stays_excluded_with_protected_permission(self) -> None:
        for validity in MeasurementValidity:
            if validity in {MeasurementValidity.VALID_OBSERVED, MeasurementValidity.VALID_PROTECTED}:
                continue
            with self.subTest(validity=validity):
                row = list(_row())
                row[2] = _attempt("invalid", validity=validity)
                pairs = build_fidelity_pairs([tuple(row)], endpoint="score", allow_protected=True)
                self.assertEqual(pairs, ())

    def test_order_is_preserved_and_controls_can_be_shared(self) -> None:
        first = _row("z")
        second = _row("a")
        shared = (second[0], first[1], second[2], first[3])
        pairs = build_fidelity_pairs(iter((first, shared)), endpoint="score")
        self.assertEqual(tuple(pair.proxy_attempt_id for pair in pairs), ("z-proxy", "a-proxy"))
        self.assertEqual(pairs[0].target_control_id, pairs[1].target_control_id)

    def test_duplicate_experiments_cannot_inflate_evidence(self) -> None:
        row = _row()
        with self.assertRaises(ValueError):
            build_fidelity_pairs([row, row], endpoint="score")
        other = _row("b")
        with self.assertRaises(ValueError):
            build_fidelity_pairs([row, (other[0], other[1], row[2], other[3])], endpoint="score")

    def test_self_control_is_rejected(self) -> None:
        proxy, _, target, control = _row()
        with self.assertRaises(ValueError):
            build_fidelity_pairs([(proxy, proxy, target, control)], endpoint="score")

    def test_invalid_definitions_fail_before_consuming_rows(self) -> None:
        for endpoint in ("", "  ", None):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                build_fidelity_pairs([], endpoint=endpoint)
        with self.assertRaises(ValueError):
            build_fidelity_pairs([], endpoint="score", direction="other")
        for value in (1, "true", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                build_fidelity_pairs([], endpoint="score", allow_protected=value)


class FidelityEvaluationTests(TestCase):
    def test_perfect_agreement_is_trusted_at_six_pairs(self) -> None:
        pairs = _pairs((-3, -2, -1, 1, 2, 3), (-30, -20, -10, 10, 20, 30))
        report = evaluate_yardstick_fidelity(iter(pairs))
        self.assertEqual(report.status, YardstickStatus.TRUSTED)
        self.assertEqual(report.n_pairs, 6)
        self.assertEqual(report.spearman_rho, 1.0)
        self.assertEqual(report.sign_agreement, 1.0)
        self.assertEqual(report.sign_pairs, 6)
        self.assertEqual(report.proxy_wins, 3)
        self.assertEqual(report.false_winners, 0)
        self.assertEqual(report.false_winner_rate, 0.0)
        self.assertEqual(report.window_size, 6)
        self.assertEqual(report.window_spearman_rho, 1.0)
        self.assertIsNone(report.window_drop)

    def test_spearman_uses_average_ranks_for_ties_on_both_axes(self) -> None:
        pairs = _pairs((1, 2, 2, 3), (1, 1, 2, 3))
        report = evaluate_yardstick_fidelity(pairs, min_pairs=4, window_size=4)
        self.assertAlmostEqual(report.spearman_rho, 5 / 6, places=14)
        self.assertAlmostEqual(report.window_spearman_rho, 5 / 6, places=14)
        self.assertEqual(report.status, YardstickStatus.TRUSTED)

    def test_spearman_is_based_on_ranks_instead_of_magnitudes(self) -> None:
        pairs = _pairs((1, 2, 3, 4, 5, 6), (1, 10, 100, 1000, 10000, 100000))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertEqual(report.spearman_rho, 1.0)
        self.assertEqual(report.status, YardstickStatus.TRUSTED)

    def test_reverse_ranks_trigger_drift_even_when_all_signs_agree(self) -> None:
        pairs = _pairs((1, 2, 3, 4, 5, 6), (6, 5, 4, 3, 2, 1))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertEqual(report.spearman_rho, -1.0)
        self.assertEqual(report.sign_agreement, 1.0)
        self.assertEqual(report.false_winner_rate, 0.0)
        self.assertEqual(report.status, YardstickStatus.YARDSTICK_DRIFT)

    def test_noise_bands_are_independent_and_include_boundaries(self) -> None:
        pairs = _pairs(
            (1, -1, 2, 3, -2, -3, 4, 0),
            (9, -9, 2, 3, -2, 4, -4, 0),
        )
        report = evaluate_yardstick_fidelity(pairs, proxy_noise_eps=1.0, target_noise_eps=2.0)
        self.assertEqual(report.sign_pairs, 3)
        self.assertAlmostEqual(report.sign_agreement, 1 / 3)
        self.assertEqual(report.proxy_wins, 3)
        self.assertEqual(report.false_winners, 2)
        self.assertAlmostEqual(report.false_winner_rate, 2 / 3)
        self.assertEqual(report.proxy_noise_eps, 1.0)
        self.assertEqual(report.target_noise_eps, 2.0)

    def test_noise_does_not_remove_pairs_from_rank_correlation(self) -> None:
        pairs = _pairs((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 6))
        report = evaluate_yardstick_fidelity(pairs, proxy_noise_eps=10.0, target_noise_eps=10.0)
        self.assertEqual(report.n_pairs, 6)
        self.assertEqual(report.spearman_rho, 1.0)
        self.assertEqual(report.sign_pairs, 0)
        self.assertIsNone(report.sign_agreement)
        self.assertEqual(report.proxy_wins, 0)
        self.assertIsNone(report.false_winner_rate)
        self.assertEqual(report.status, YardstickStatus.DEGRADED)

    def test_four_false_wins_trigger_early_drift(self) -> None:
        pairs = _pairs((1, 2, 3, 4), (-1, -2, -3, -4))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertEqual(report.n_pairs, 4)
        self.assertEqual(report.proxy_wins, 4)
        self.assertEqual(report.false_winners, 4)
        self.assertEqual(report.false_winner_rate, 1.0)
        self.assertEqual(report.status, YardstickStatus.YARDSTICK_DRIFT)

    def test_four_unconfirmed_wins_inside_target_noise_trigger_drift(self) -> None:
        pairs = _pairs((1, 2, 3, 4), (0.0, 0.1, -0.1, 0.05))
        report = evaluate_yardstick_fidelity(pairs, target_noise_eps=0.1)
        self.assertEqual(report.false_winners, 4)
        self.assertIsNone(report.sign_agreement)
        self.assertEqual(report.status, YardstickStatus.YARDSTICK_DRIFT)

    def test_exact_early_drift_threshold_is_inclusive(self) -> None:
        pairs = _pairs((1, 2, 3, 4), (-1, 0, -3, 4))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertEqual(report.false_winner_rate, 0.75)
        self.assertEqual(report.status, YardstickStatus.YARDSTICK_DRIFT)

    def test_three_false_wins_do_not_trigger_early_drift(self) -> None:
        pairs = _pairs((1, 2, 3, -1, -2), (-1, -2, -3, 1, 2))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertEqual(report.proxy_wins, 3)
        self.assertEqual(report.false_winner_rate, 1.0)
        self.assertEqual(report.status, YardstickStatus.INSUFFICIENT_DATA)

    def test_half_false_wins_below_minimum_are_insufficient(self) -> None:
        pairs = _pairs((1, 2, 3, 4), (-1, -2, 3, 4))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertEqual(report.false_winner_rate, 0.5)
        self.assertEqual(report.status, YardstickStatus.INSUFFICIENT_DATA)

    def test_five_perfect_pairs_are_still_insufficient(self) -> None:
        pairs = _pairs((1, 2, 3, 4, 5), (1, 2, 3, 4, 5))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertEqual(report.spearman_rho, 1.0)
        self.assertEqual(report.status, YardstickStatus.INSUFFICIENT_DATA)
        self.assertIsNone(report.window_spearman_rho)
        self.assertIsNone(report.window_drop)

    def test_half_false_wins_trigger_drift_despite_perfect_ranking(self) -> None:
        pairs = _pairs((1, 2, 3, 4, 5, 6), (-2, -1, 0, 1, 2, 3))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertEqual(report.spearman_rho, 1.0)
        self.assertEqual(report.false_winner_rate, 0.5)
        self.assertEqual(report.status, YardstickStatus.YARDSTICK_DRIFT)

    def test_trust_sign_and_false_winner_boundaries_are_inclusive(self) -> None:
        pairs = _pairs(
            (-5, -4, -3, -2, -1, 1, 2, 3, 4, 5),
            (-5, -4, -3, -2, 1, -1, 2, 3, 4, 5),
        )
        report = evaluate_yardstick_fidelity(pairs, window_size=10)
        self.assertGreaterEqual(report.spearman_rho, 0.70)
        self.assertEqual(report.sign_agreement, 0.80)
        self.assertEqual(report.false_winner_rate, 0.20)
        self.assertEqual(report.status, YardstickStatus.TRUSTED)

    def test_intermediate_rank_correlation_is_degraded(self) -> None:
        pairs = _pairs((1, 2, 3, 4, 5, 6), (4, 2, 3, 1, 5, 6))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertAlmostEqual(report.spearman_rho, 17 / 35)
        self.assertEqual(report.sign_agreement, 1.0)
        self.assertEqual(report.false_winner_rate, 0.0)
        self.assertEqual(report.status, YardstickStatus.DEGRADED)

    def test_intermediate_false_winner_rate_is_degraded(self) -> None:
        pairs = _pairs((1, 2, 3, 4, 5, 6), (-1, 0, 1, 2, 3, 4))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertEqual(report.spearman_rho, 1.0)
        self.assertAlmostEqual(report.false_winner_rate, 1 / 3)
        self.assertEqual(report.status, YardstickStatus.DEGRADED)

    def test_low_sign_agreement_prevents_trust(self) -> None:
        pairs = _pairs((-5, -4, -3, -2, -1, 1, 2, 3), (-3, -2, -1, 1, 2, 3, 4, 5))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertEqual(report.spearman_rho, 1.0)
        self.assertEqual(report.sign_agreement, 0.75)
        self.assertEqual(report.false_winner_rate, 0.0)
        self.assertEqual(report.status, YardstickStatus.DEGRADED)

    def test_recent_window_drift_overrides_trusted_global_statistics(self) -> None:
        proxy = tuple(range(1, 13))
        target = (1, 2, 3, 4, 5, 6, 12, 11, 10, 9, 8, 7)
        report = evaluate_yardstick_fidelity(_pairs(proxy, target))
        self.assertGreaterEqual(report.spearman_rho, 0.70)
        self.assertEqual(report.sign_agreement, 1.0)
        self.assertEqual(report.false_winner_rate, 0.0)
        self.assertEqual(report.window_spearman_rho, -1.0)
        self.assertAlmostEqual(report.window_drop, report.spearman_rho + 1.0)
        self.assertGreaterEqual(report.window_drop, 0.35)
        self.assertEqual(report.status, YardstickStatus.YARDSTICK_DRIFT)

    def test_recent_recovery_does_not_count_as_window_drop(self) -> None:
        proxy = tuple(range(1, 13))
        target = (6, 5, 4, 3, 2, 1, 7, 8, 9, 10, 11, 12)
        report = evaluate_yardstick_fidelity(_pairs(proxy, target))
        self.assertEqual(report.window_spearman_rho, 1.0)
        self.assertLess(report.window_drop, 0.0)
        self.assertEqual(report.status, YardstickStatus.TRUSTED)

    def test_custom_window_uses_only_latest_pairs(self) -> None:
        pairs = _pairs((1, 2, 3, 4, 5, 6, 7, 8), (1, 2, 3, 4, 5, 8, 7, 6))
        report = evaluate_yardstick_fidelity(pairs, window_size=3)
        self.assertEqual(report.window_size, 3)
        self.assertEqual(report.window_spearman_rho, -1.0)
        self.assertEqual(report.status, YardstickStatus.YARDSTICK_DRIFT)

    def test_constant_measurements_have_undefined_correlation(self) -> None:
        for proxy, target in (
            ((1, 1, 1, 1, 1, 1), (1, 2, 3, 4, 5, 6)),
            ((1, 2, 3, 4, 5, 6), (1, 1, 1, 1, 1, 1)),
            ((0, 0, 0, 0, 0, 0), (0, 0, 0, 0, 0, 0)),
        ):
            with self.subTest(proxy=proxy, target=target):
                report = evaluate_yardstick_fidelity(_pairs(proxy, target))
                self.assertIsNone(report.spearman_rho)
                self.assertIsNone(report.window_spearman_rho)
                self.assertIsNone(report.window_drop)
                self.assertEqual(report.status, YardstickStatus.DEGRADED)

    def test_constant_recent_window_prevents_trust(self) -> None:
        pairs = _pairs(
            (-2, -1, 2, 3, 1, 1, 1, 1, 1, 1),
            (-2, -1, 2, 3, 1, 1, 1, 1, 1, 1),
        )
        report = evaluate_yardstick_fidelity(pairs, window_size=6)
        self.assertEqual(report.spearman_rho, 1.0)
        self.assertEqual(report.sign_agreement, 1.0)
        self.assertEqual(report.false_winner_rate, 0.0)
        self.assertIsNone(report.window_spearman_rho)
        self.assertIsNone(report.window_drop)
        self.assertEqual(report.status, YardstickStatus.DEGRADED)

    def test_no_proxy_winners_cannot_establish_trust(self) -> None:
        pairs = _pairs((-6, -5, -4, -3, -2, -1), (-6, -5, -4, -3, -2, -1))
        report = evaluate_yardstick_fidelity(pairs)
        self.assertEqual(report.sign_agreement, 1.0)
        self.assertEqual(report.proxy_wins, 0)
        self.assertIsNone(report.false_winner_rate)
        self.assertEqual(report.status, YardstickStatus.DEGRADED)

    def test_empty_history_is_serializable_and_insufficient(self) -> None:
        report = evaluate_yardstick_fidelity([])
        self.assertEqual(report.status, YardstickStatus.INSUFFICIENT_DATA)
        self.assertEqual(report.n_pairs, 0)
        self.assertIsNone(report.endpoint)
        self.assertIsNone(report.direction)
        self.assertIsNone(report.spearman_rho)
        self.assertIsNone(report.sign_agreement)
        self.assertIsNone(report.false_winner_rate)
        self.assertIsNone(report.window_spearman_rho)
        self.assertIsNone(report.window_drop)
        self.assertEqual(json.loads(canonical_json(report)), to_wire(report))

    def test_mixed_endpoints_and_directions_are_rejected(self) -> None:
        pair = FidelityPair("score", 1.0, 2.0)
        for other in (replace(pair, endpoint="other"), replace(pair, direction="min")):
            with self.subTest(other=other), self.assertRaises(ValueError):
                evaluate_yardstick_fidelity([pair, other])

    def test_invalid_manual_deltas_are_rejected(self) -> None:
        for value in (True, False, None, "1", float("nan"), float("inf"), -float("inf"), 10**400):
            for field in ("proxy_delta", "target_delta"):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    pair = replace(FidelityPair("score", 1.0, 1.0), **{field: value})
                    evaluate_yardstick_fidelity([pair])

    def test_duplicate_prebuilt_pairs_are_rejected(self) -> None:
        pair = build_fidelity_pairs([_row()], endpoint="score")[0]
        with self.assertRaises(ValueError):
            evaluate_yardstick_fidelity([pair, pair])

    def test_invalid_noise_thresholds_are_rejected(self) -> None:
        for name in ("proxy_noise_eps", "target_noise_eps"):
            for value in (-1.0, True, None, "0", float("nan"), float("inf"), 10**400):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    evaluate_yardstick_fidelity([], **{name: value})

    def test_invalid_counts_are_rejected(self) -> None:
        for name in ("min_pairs", "window_size"):
            for value in (-1, 0, 1, True, 2.5, None, "6"):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    evaluate_yardstick_fidelity([], **{name: value})

    def test_pairs_and_reports_are_frozen_wire_dtos(self) -> None:
        pair = build_fidelity_pairs([_row()], endpoint="score")[0]
        report = evaluate_yardstick_fidelity([pair])
        self.assertIsInstance(pair, FrozenDTO)
        self.assertIsInstance(report, FrozenDTO)
        self.assertIsInstance(report, FidelityReport)
        with self.assertRaises(FrozenInstanceError):
            pair.proxy_delta = 0.0
        with self.assertRaises(FrozenInstanceError):
            report.status = YardstickStatus.TRUSTED
        self.assertEqual(json.loads(canonical_json(pair)), to_wire(pair))
        self.assertEqual(json.loads(canonical_json(report))["status"], "INSUFFICIENT_DATA")


class ProtectedSurrogateTests(TestCase):
    def test_default_surrogate_excludes_protected_measurements(self) -> None:
        protected = _sample("protected", 99.0, 0.5, validity=MeasurementValidity.VALID_PROTECTED)
        model = _surrogate().fit([protected])
        self.assertFalse(model.allow_protected)
        self.assertIsNone(model.predict({"x": 0.5}))

    def test_explicit_false_excludes_protected_measurements(self) -> None:
        protected = _sample("protected", 99.0, 0.5, validity=MeasurementValidity.VALID_PROTECTED)
        model = _surrogate(allow_protected=False).fit([protected])
        self.assertIsNone(model.predict({"x": 0.5}))

    def test_explicit_true_accepts_protected_measurements(self) -> None:
        protected = _sample("protected", 99.0, 0.5, validity=MeasurementValidity.VALID_PROTECTED)
        model = _surrogate(allow_protected=True).fit([protected])
        prediction = model.predict({"x": 0.5})
        self.assertIsInstance(prediction, SurrogatePrediction)
        self.assertEqual(prediction.estimate, 99.0)
        self.assertEqual(prediction.nearest_distance, 0.0)
        self.assertEqual(prediction.neighbor_attempt_ids, ("protected",))
        self.assertEqual(prediction.evidence_refs, ("evidence:protected",))

    def test_protected_point_cannot_influence_default_prediction_or_evidence(self) -> None:
        observed = _sample("observed", 2.0, 0.0)
        protected = _sample("protected", 1000.0, 1.0, validity=MeasurementValidity.VALID_PROTECTED)
        model = _surrogate().fit([observed, protected])
        prediction = model.predict({"x": 1.0})
        self.assertIsNotNone(prediction)
        self.assertEqual(prediction.estimate, 2.0)
        self.assertEqual(prediction.nearest_distance, 1.0)
        self.assertEqual(prediction.neighbor_attempt_ids, ("observed",))
        self.assertEqual(prediction.evidence_refs, ("evidence:observed",))

    def test_protected_exact_match_is_available_only_with_permission(self) -> None:
        observed = _sample("observed", 2.0, 0.0)
        protected = _sample("protected", 1000.0, 1.0, validity=MeasurementValidity.VALID_PROTECTED)
        model = _surrogate(allow_protected=True).fit([observed, protected])
        prediction = model.predict({"x": 1.0})
        self.assertIsNotNone(prediction)
        self.assertEqual(prediction.estimate, 1000.0)
        self.assertEqual(prediction.neighbor_attempt_ids, ("protected",))
        self.assertEqual(prediction.evidence_refs, ("evidence:protected",))

    def test_protected_samples_do_not_count_toward_default_warmup(self) -> None:
        samples = [
            _sample("first", 1.0, 0.0),
            _sample("second", 2.0, 0.5),
            _sample("protected", 3.0, 1.0, validity=MeasurementValidity.VALID_PROTECTED),
        ]
        for permission in (False, True):
            with self.subTest(permission=permission):
                model = NumericSurrogate(
                    {"x": (0.0, 1.0)},
                    ruler="primary",
                    endpoint="score",
                    direction="max",
                    warmup=3,
                    allow_protected=permission,
                ).fit(samples)
                prediction = model.predict({"x": 0.5})
                if permission:
                    self.assertIsNotNone(prediction)
                    self.assertEqual(prediction.estimate, 2.0)
                else:
                    self.assertIsNone(prediction)

    def test_observed_measurements_remain_available_in_both_modes(self) -> None:
        for permission in (False, True):
            with self.subTest(permission=permission):
                model = _surrogate(allow_protected=permission).fit([_sample("observed", 7.0, 0.5)])
                prediction = model.predict({"x": 0.5})
                self.assertIsNotNone(prediction)
                self.assertEqual(prediction.estimate, 7.0)
                self.assertEqual(prediction.neighbor_attempt_ids, ("observed",))

    def test_protected_permission_preserves_other_quality_filters(self) -> None:
        unclean = next(item for item in ImplementationAssessment if item != ImplementationAssessment.CLEAN)
        changes = (
            {"state": AttemptState.FAILED},
            {"state": AttemptState.REUSED},
            {"implementation_assessment": unclean},
            {"scientific_assessment": ScientificAssessment.RETRACTED},
            {"evidence_refs": ()},
            {"metrics": {}},
            {"metrics": {"score": True}},
            {"metrics": {"score": float("nan")}},
            {"metrics": {"score": float("inf")}},
        )
        for change in changes:
            with self.subTest(change=change):
                sample = _sample(
                    "protected",
                    10.0,
                    0.5,
                    validity=MeasurementValidity.VALID_PROTECTED,
                    **change,
                )
                model = _surrogate(allow_protected=True).fit([sample])
                self.assertIsNone(model.predict({"x": 0.5}))

    def test_other_validities_are_never_admitted(self) -> None:
        for validity in MeasurementValidity:
            if validity in {MeasurementValidity.VALID_OBSERVED, MeasurementValidity.VALID_PROTECTED}:
                continue
            for permission in (False, True):
                with self.subTest(validity=validity, permission=permission):
                    sample = _sample("invalid", 10.0, 0.5, validity=validity)
                    model = _surrogate(allow_protected=permission).fit([sample])
                    self.assertIsNone(model.predict({"x": 0.5}))

    def test_ruler_trust_flags_and_bounds_still_apply(self) -> None:
        sample = _sample("protected", 10.0, 0.5, validity=MeasurementValidity.VALID_PROTECTED)
        invalid_samples = (
            replace(sample, ruler="different"),
            replace(sample, trust_flags=("untrusted",)),
            replace(sample, params={"x": 2.0}),
            replace(sample, params={"x": True}),
            replace(sample, params={}),
        )
        for invalid in invalid_samples:
            with self.subTest(params=invalid.params, ruler=invalid.ruler, flags=invalid.trust_flags):
                model = _surrogate(allow_protected=True).fit([invalid])
                self.assertIsNone(model.predict({"x": 0.5}))

    def test_refit_discards_previous_history(self) -> None:
        model = _surrogate()
        model.fit([_sample("observed", 2.0, 0.5)])
        self.assertIsNotNone(model.predict({"x": 0.5}))
        protected = _sample("protected", 9.0, 0.5, validity=MeasurementValidity.VALID_PROTECTED)
        model.fit([protected])
        self.assertIsNone(model.predict({"x": 0.5}))

    def test_truthy_non_boolean_cannot_enable_protected_measurements(self) -> None:
        for value in (1, 0, "false", "true", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _surrogate(allow_protected=value)

    def test_duplicate_admitted_attempts_are_rejected(self) -> None:
        observed = _sample("observed", 1.0, 0.5)
        with self.assertRaises(ValueError):
            _surrogate().fit([observed, observed])
        protected = _sample("protected", 1.0, 0.5, validity=MeasurementValidity.VALID_PROTECTED)
        with self.assertRaises(ValueError):
            _surrogate(allow_protected=True).fit([protected, protected])

    def test_excluded_protected_duplicate_does_not_affect_observed_history(self) -> None:
        protected = _sample("same", 100.0, 0.5, validity=MeasurementValidity.VALID_PROTECTED)
        observed = _sample("same", 2.0, 0.5)
        model = _surrogate().fit([protected, observed])
        prediction = model.predict({"x": 0.5})
        self.assertIsNotNone(prediction)
        self.assertEqual(prediction.estimate, 2.0)


class PreflightContractTests(TestCase):
    def test_pack_id_is_preserved(self) -> None:
        self.assertEqual(PACK_ID, "pack:preflight")

    def test_status_wire_values_are_stable(self) -> None:
        self.assertEqual(
            {item.value for item in YardstickStatus},
            {"INSUFFICIENT_DATA", "TRUSTED", "DEGRADED", "YARDSTICK_DRIFT"},
        )

    def test_production_package_contains_no_assert_statements(self) -> None:
        package = Path(__file__).resolve().parents[1] / "looplab" / "packs" / "preflight"
        self.assertTrue(package.is_dir())
        sources = sorted(package.rglob("*.py"))
        self.assertTrue(sources)
        violations = []
        for source in sources:
            tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
            for node in ast.walk(tree):
                if isinstance(node, ast.Assert):
                    violations.append(f"{source.relative_to(package)}:{node.lineno}")
        self.assertEqual(violations, [])
