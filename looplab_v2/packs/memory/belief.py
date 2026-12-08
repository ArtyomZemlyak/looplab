"""Diagnostic belief projections over already authorized card evidence."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
import unicodedata

from looplab_v2.protocol.dto import content_digest


class BeliefVerdict(StrEnum):
    ABANDONED = "abandoned"
    OPEN = "open"
    TESTED = "tested"
    TESTING = "testing"
    SUPPORTED = "supported"


_RANK = {verdict: rank for rank, verdict in enumerate(BeliefVerdict)}


@dataclass(frozen=True, slots=True)
class BeliefCard:
    namespace_id: str
    study_id: str
    card_id: str
    direction: str
    seed_statement: str
    concept_ids: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    substituted_refs: tuple[str, ...] = ()
    verdict: BeliefVerdict = BeliefVerdict.OPEN
    belief_id: str = ""

    def text_key(self) -> str:
        normalized = " ".join(unicodedata.normalize("NFKC", self.seed_statement).casefold().split())
        return self.belief_id or (content_digest(normalized) if normalized else "")


@dataclass(frozen=True, slots=True)
class Belief:
    namespace_id: str
    study_id: str
    direction: str
    belief_id: str
    card_ids: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    verdict: BeliefVerdict


def grouped_beliefs(cards: Iterable[BeliefCard]) -> tuple[Belief, ...]:
    groups: dict[tuple[str, str, str, str], list[BeliefCard]] = {}
    for card in cards:
        if key := card.text_key():
            groups.setdefault((card.namespace_id, card.study_id, card.direction, key), []).append(card)
    return tuple(
        Belief(*key, tuple(sorted({card.card_id for card in group})), tuple(sorted({
            ref for card in group if card.verdict != BeliefVerdict.ABANDONED
            for ref in set(card.evidence_refs) - set(card.substituted_refs)
        })), max((card.verdict for card in group), key=_RANK.__getitem__))
        for key, group in sorted(groups.items())
    )


@dataclass(frozen=True, slots=True)
class BeliefKeySplit:
    namespace_id: str
    study_id: str
    direction: str
    concept_ids: tuple[str, ...]
    beliefs: tuple[Belief, ...]
    seed_statements: tuple[str, ...]


def belief_key_split(cards: Iterable[BeliefCard]) -> tuple[BeliefKeySplit, ...]:
    """Show where a concept-keyed identity would combine distinct text-keyed beliefs."""
    groups: dict[tuple[str, str, str, tuple[str, ...]], list[BeliefCard]] = {}
    for card in cards:
        concepts = tuple(sorted(set(card.concept_ids) - {""}))
        if concepts and card.text_key():
            groups.setdefault((card.namespace_id, card.study_id, card.direction, concepts), []).append(card)
    splits = []
    for key, group in sorted(groups.items()):
        beliefs = grouped_beliefs(group)
        if len(beliefs) > 1:
            statements = tuple(sorted({card.seed_statement for card in group if card.seed_statement}))
            splits.append(BeliefKeySplit(*key, beliefs, statements))
    return tuple(splits)
