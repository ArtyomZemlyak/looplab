"""Exact implementation identity and advisory concept/cue novelty over authorized history."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from looplab_v2.protocol.dto import FrozenDTO, JSONMap, canonical_json

from ..memory.memora import Abstraction, tokenize


@dataclass(frozen=True, slots=True)
class NoveltyRecord(FrozenDTO):
    experiment_id: str
    scope_key: str
    code_closure_digest: str = ""
    applied_config_digest: str = ""
    params: JSONMap = field(default_factory=dict)
    concept_ids: tuple[str, ...] = ()
    abstraction: Abstraction | None = None

    @property
    def identity(self) -> tuple[str, str, str] | None:
        if self.code_closure_digest and self.applied_config_digest:
            return self.scope_key, self.code_closure_digest, self.applied_config_digest
        return None


class NoveltyLabel(StrEnum):
    DUPLICATE = "duplicate"
    CONFIG_VARIANT = "config_variant"
    DIFFERENT_IMPLEMENTATION = "different_implementation"
    PARAPHRASE = "possible_paraphrase"
    RELATED_DIRECTION = "related_direction"
    NO_MATCH = "no_match"


@dataclass(frozen=True, slots=True)
class NoveltyGrade:
    label: NoveltyLabel
    match_id: str | None = None
    shared_concepts: tuple[str, ...] = ()
    shared_cues: tuple[str, ...] = ()
    params_equal: bool | None = None
    similarity: float = 0.0

    @property
    def duplicate(self) -> bool:
        return self.label == NoveltyLabel.DUPLICATE


class NoveltyIndex:
    """Index a namespace's ACL-filtered history and global Concept neighbor edges."""

    def __init__(
        self, records: Iterable[NoveltyRecord], *, concept_neighbors: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        self.records: dict[str, NoveltyRecord] = {}
        self._exact: dict[tuple[str, str, str], list[str]] = defaultdict(list)
        self._code: dict[tuple[str, str], set[str]] = defaultdict(set)
        self._concepts: dict[str, set[str]] = defaultdict(set)
        self._cues: dict[str, set[str]] = defaultdict(set)
        self._neighbors: dict[str, set[str]] = defaultdict(set)
        for concept, neighbors in (concept_neighbors or {}).items():
            for neighbor in neighbors:
                self._neighbors[concept].add(neighbor)
                self._neighbors[neighbor].add(concept)
        for record in sorted(records, key=lambda row: row.experiment_id):
            key = record.experiment_id
            if not key or not record.scope_key or key in self.records:
                raise ValueError("Novelty records require unique experiment IDs and known scopes")
            self.records[key] = record
            if record.identity:
                self._exact[record.identity].append(key)
            if record.code_closure_digest:
                self._code[record.scope_key, record.code_closure_digest].add(key)
            for concept in record.concept_ids:
                self._concepts[concept].add(key)
            if record.abstraction:
                for cue in record.abstraction.cue_terms:
                    self._cues[cue].add(key)

    def neighbors(
        self, candidate: NoveltyRecord, *, limit: int = 20,
    ) -> tuple[tuple[str, float, tuple[str, ...], tuple[str, ...]], ...]:
        """Rank lexical/semantic neighbors from postings without comparing parameter dictionaries."""
        direct = set(candidate.concept_ids)
        extended = direct | {neighbor for concept in direct for neighbor in self._neighbors.get(concept, ())}
        cues = candidate.abstraction.cue_terms if candidate.abstraction else frozenset()
        candidates: set[str] = set()
        for concept in extended:
            candidates.update(self._concepts.get(concept, ()))
        for cue in cues:
            candidates.update(self._cues.get(cue, ()))
        if candidate.code_closure_digest:
            candidates.update(self._code.get((candidate.scope_key, candidate.code_closure_digest), ()))
        candidates.discard(candidate.experiment_id)

        matches = []
        for key in candidates:
            record = self.records[key]
            record_concepts = set(record.concept_ids)
            record_cues = record.abstraction.cue_terms if record.abstraction else frozenset()
            common_concepts = extended & record_concepts
            common_cues = cues & record_cues
            concept_weight = len(direct & common_concepts) + 0.5 * len(common_concepts - direct)
            concept_score = concept_weight / max(1, len(direct | record_concepts))
            cue_score = len(common_cues) / max(1, len(cues | record_cues))
            similarity = max(concept_score, cue_score) * 0.7 + min(concept_score, cue_score) * 0.3
            matches.append((key, similarity, tuple(sorted(common_concepts)), tuple(sorted(common_cues))))
        return tuple(sorted(matches, key=lambda row: (-row[1], row[0]))[:max(0, limit)])

    def grade(self, candidate: NoveltyRecord, *, paraphrase_threshold: float = 0.55) -> NoveltyGrade:
        if not 0 < paraphrase_threshold <= 1:
            raise ValueError("Invalid paraphrase threshold")
        # Only the two applied digests can establish exact identity. Complete this
        # lookup before even looking at the parameter dictionaries or neighbor ranks.
        if candidate.identity is not None:
            for key in self._exact.get(candidate.identity, ()):
                if key != candidate.experiment_id:
                    return NoveltyGrade(NoveltyLabel.DUPLICATE, key, similarity=1.0)

        ranked = self.neighbors(candidate, limit=1)
        if candidate.code_closure_digest and candidate.applied_config_digest:
            variants = self._code.get((candidate.scope_key, candidate.code_closure_digest), ())
            variants = sorted(
                key for key in variants if key != candidate.experiment_id
                and self.records[key].applied_config_digest
                and self.records[key].applied_config_digest != candidate.applied_config_digest
            )
            if variants:
                match = next((row for row in ranked if row[0] in variants), None)
                key, similarity, concepts, cues = match or (variants[0], 0.0, (), ())
                return NoveltyGrade(NoveltyLabel.CONFIG_VARIANT, key, concepts, cues,
                                    canonical_json(candidate.params) == canonical_json(self.records[key].params),
                                    similarity)
        if not ranked:
            return NoveltyGrade(NoveltyLabel.NO_MATCH)
        key, similarity, concepts, cues = ranked[0]
        record = self.records[key]
        same_params = canonical_json(candidate.params) == canonical_json(record.params)
        if (candidate.code_closure_digest and record.code_closure_digest
                and candidate.code_closure_digest != record.code_closure_digest):
            label = NoveltyLabel.DIFFERENT_IMPLEMENTATION
        elif similarity >= paraphrase_threshold:
            label = NoveltyLabel.PARAPHRASE
        else:
            label = NoveltyLabel.RELATED_DIRECTION
        return NoveltyGrade(label, key, concepts, cues, same_params, similarity)


def grade_novelty(
    candidate: NoveltyRecord, history: NoveltyIndex | Iterable[NoveltyRecord],
    *, paraphrase_threshold: float = 0.55,
) -> NoveltyGrade:
    index = history if isinstance(history, NoveltyIndex) else NoveltyIndex(history)
    return index.grade(candidate, paraphrase_threshold=paraphrase_threshold)


def novelty_recall(
    index: NoveltyIndex, examples: Iterable[tuple[NoveltyRecord, frozenset[str]]], *, k: int = 20,
) -> float | None:
    """Offline recall at k over adjudicated candidate-to-neighbor pairs."""
    found = total = 0
    for candidate, expected in examples:
        predicted = {row[0] for row in index.neighbors(candidate, limit=k)}
        total += len(expected)
        found += len(expected & predicted)
    return found / total if total else None


def taxonomy_dedup(aliases: Mapping[str, Iterable[str]]) -> tuple[tuple[str, ...], ...]:
    """Report exact multilingual alias collisions for offline taxonomy review."""
    by_phrase: dict[tuple[str, ...], set[str]] = defaultdict(set)
    for concept, names in aliases.items():
        for name in names:
            if phrase := tokenize(name):
                by_phrase[phrase].add(concept)
    return tuple(sorted({tuple(sorted(ids)) for ids in by_phrase.values() if len(ids) > 1}))
