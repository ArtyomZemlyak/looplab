"""Rank fusion for lexical, vector and Memora cue retrieval."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from math import fsum, hypot, isfinite, log1p
from typing import Literal

from .memora import tokenize


@dataclass(frozen=True, slots=True)
class HybridHit:
    entity_id: str
    score: float
    source_ranks: tuple[tuple[str, int], ...]


def hybrid_merge(
    lexical: Mapping[str, float], vector: Mapping[str, float], cues: Mapping[str, float],
    *, weights: Mapping[str, float] | None = None, method: Literal["rrf", "weighted"] = "rrf",
    rank_constant: int = 60, limit: int = 20,
) -> tuple[HybridHit, ...]:
    """Fuse authorized IDs from independent retrievers using ranks or normalized scores."""
    if method not in {"rrf", "weighted"} or rank_constant < 0:
        raise ValueError("Invalid fusion method or rank constant")
    weights = {} if weights is None else weights
    sources = {"lexical": lexical, "vector": vector, "cue": cues}
    if set(weights) - sources.keys() or any(not isfinite(w) or w < 0 for w in weights.values()):
        raise ValueError("Invalid retrieval weights")

    scores: Counter[str] = Counter()
    ranks: dict[str, list[tuple[str, int]]] = {}
    for source, values in sources.items():
        weight = weights.get(source, 1.0)
        if not weight:
            continue
        ranked = sorted(
            ((entity_id, score) for entity_id, score in values.items() if isfinite(score) and score > 0),
            key=lambda row: (-row[1], row[0]),
        )
        for rank, (entity_id, score) in enumerate(ranked, 1):
            contribution = (
                1 / (rank_constant + rank) if method == "rrf" else score / ranked[0][1]
            )
            scores[entity_id] += weight * contribution
            ranks.setdefault(entity_id, []).append((source, rank))

    return tuple(
        HybridHit(entity_id, scores[entity_id], tuple(ranks[entity_id]))
        for entity_id in sorted(scores, key=lambda key: (-scores[key], key))[:max(0, limit)]
    )


def lexical_scores(query: str, documents: Mapping[str, str]) -> dict[str, float]:
    """Compute BM25 over an already authorized document set."""
    terms = sorted(set(tokenize(query)))
    if not terms or not documents:
        return {}
    counts = {entity_id: Counter(tokenize(text)) for entity_id, text in documents.items()}
    lengths = {entity_id: frequencies.total() for entity_id, frequencies in counts.items()}
    size = len(counts)
    average = sum(lengths.values()) / size
    if not average:
        return {}
    df = {term: sum(term in frequencies for frequencies in counts.values()) for term in terms}
    idf = {term: log1p((size - df[term] + 0.5) / (df[term] + 0.5)) for term in terms}
    scores = {}
    for entity_id, frequencies in counts.items():
        scale = 1.5 * (0.25 + 0.75 * lengths[entity_id] / average)
        score = fsum(
            idf[term] * (2.5 * frequencies[term] / (frequencies[term] + scale))
            for term in terms if term in frequencies
        )
        if score:
            scores[entity_id] = score
    return scores


def vector_scores(query: Sequence[float], vectors: Mapping[str, Sequence[float]]) -> dict[str, float]:
    """Return positive cosine similarities for authorized vectors."""
    def unit(values: Iterable[float]) -> tuple[float, ...]:
        values = tuple(values)
        if not values or any(not isfinite(value) for value in values):
            raise ValueError("Vector coordinates must be finite")
        scale = max(abs(value) for value in values)
        if not scale:
            return values
        scaled = tuple(value / scale for value in values)
        norm = hypot(*scaled)
        return tuple(value / norm for value in scaled)

    left = unit(query)
    scores = {}
    for entity_id, vector in vectors.items():
        if len(left) != len(vector):
            raise ValueError("Vector dimensions must match")
        score = fsum(a * b for a, b in zip(left, unit(vector), strict=True))
        if score > 0:
            scores[entity_id] = min(score, 1.0)
    return scores
