"""Generate draft single-factor ablation Cards tied to a measured control."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from looplab_v2.protocol.commands import CardPayload
from looplab_v2.protocol.dto import (
    CardDependencies, FrozenDTO, Hypothesis, JSONMap, ProtocolRevision, Study, canonical_json,
    content_digest,
)

from .foresight import FullFidelityReceipt, PredictionReceipt


@dataclass(frozen=True, slots=True)
class AblationCard(FrozenDTO):
    card: CardPayload
    hypothesis: Hypothesis
    component: str
    original_value: object
    neutral_value: object
    applied_config: JSONMap
    control_attempt_id: str
    control_experiment_id: str
    ruler: str
    evidence_refs: tuple[str, ...]


def generate_ablation_cards(
    prediction: PredictionReceipt, full: FullFidelityReceipt, *, study: Study,
    revision: ProtocolRevision, question_id: str, neutral_values: Mapping[str, object],
) -> tuple[AblationCard, ...]:
    """Plan one ablation per explicitly neutralized component on the same measurement contract."""
    if (
        prediction.input_digest != full.prediction_digest or prediction.ruler != full.ruler
        or (study.namespace_id, study.task_key) != (prediction.namespace_id, prediction.task_key)
        or (study.study_id, study.protocol_rev) != (revision.study_id, revision.protocol_rev)
        or not question_id or not revision.measurement_digest or not revision.admission_digest
        or not full.ranking or full.ranking[0].candidate_id != full.winner_id
        or not full.ranking[0].attempt_id or not full.ranking[0].evidence_refs
    ):
        raise ValueError("An ablation requires a current, measured full-fidelity control")
    candidate = next((row for row in prediction.candidates if row.candidate_id == full.winner_id), None)
    if candidate is None or set(neutral_values) - candidate.params.keys():
        raise ValueError("Ablation components must exist in the measured candidate")
    winner = full.ranking[0]
    if ((winner.study_id, winner.protocol_rev, winner.eval_contract.eval_contract_id,
         winner.eval_contract.direction) != (study.study_id, study.protocol_rev, full.ruler, prediction.direction)
            or winner.eval_contract not in revision.eval_contracts or not winner.experiment_id):
        raise ValueError("The measured control belongs to a different study or measurement revision")
    dependencies = CardDependencies(winner.attempt_id, revision.measurement_digest, revision.admission_digest)
    cards = []
    for component, neutral in sorted(neutral_values.items()):
        original = candidate.params[component]
        if not component or canonical_json(original) == canonical_json(neutral):
            continue
        config = {**candidate.params, component: neutral}
        digest = content_digest((study.namespace_id, study.study_id, study.protocol_rev, full.ruler,
                                 winner, question_id, dependencies, component, config))
        hypothesis = Hypothesis(
            study.namespace_id, "ablation-hypothesis:" + digest, question_id,
            f"Neutralizing {component} changes the protected objective.",
            f"Compare the neutralized arm with control attempt {winner.attempt_id} under the same ruler.",
            full.ruler,
        )
        card = CardPayload("ablation:" + digest, hypothesis.hypothesis_id, dependencies)
        cards.append(AblationCard(card, hypothesis, component, original, neutral, config, winner.attempt_id,
                                  winner.experiment_id, full.ruler, winner.evidence_refs))
    return tuple(cards)
