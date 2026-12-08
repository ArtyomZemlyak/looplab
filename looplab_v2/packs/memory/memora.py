"""Memora-style abstractions, consolidation, and cue expansion over authorized partitions."""

from __future__ import annotations

from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from threading import RLock
import unicodedata

from looplab_v2.protocol.dto import content_digest

_STOP = frozenset({
    "a", "an", "and", "are", "as", "at", "by", "for", "from",
    "in", "is", "it", "of", "on", "or", "that", "the", "to", "with",
})


def tokenize(text: str) -> tuple[str, ...]:
    """Normalize Unicode words, retaining marks attached to letters or numbers."""
    words: list[str] = []
    word: list[str] = []
    for character in unicodedata.normalize("NFKC", text).casefold():
        category = unicodedata.category(character)[0]
        if category in {"L", "N"} or (word and category == "M"):
            word.append(character)
        elif word:
            words.append("".join(word))
            word.clear()
    if word:
        words.append("".join(word))
    return tuple(words)


@dataclass(frozen=True, slots=True)
class Abstraction:
    primary: str
    anchors: tuple[str, ...] = ()

    @property
    def cue_terms(self) -> frozenset[str]:
        # Keep whole phrases as well as tokens so callers can use distinctive multiword cues.
        phrases = (tokenize(anchor) for anchor in self.anchors)
        return frozenset(term for words in phrases for term in (*words, " ".join(words)) if term)

    def index_text(self) -> str:
        return " ".join((self.primary, *self.anchors))

    def merge(self, other: Abstraction) -> Abstraction:
        primary = min((self.primary, other.primary), key=lambda text: (-len(text), text))
        return Abstraction(primary, tuple(sorted(set(self.anchors) | set(other.anchors))))


def lexical_abstraction(text: str, *, max_anchors: int = 6, max_primary_words: int = 8) -> Abstraction:
    if max_anchors < 0 or max_primary_words < 1:
        raise ValueError("Invalid abstraction size")
    tokens = tokenize(text)
    salient = tuple(term for term in tokens if term not in _STOP) or tokens
    counts = Counter(salient)
    primary = tuple(dict.fromkeys(salient))[:max_primary_words]
    anchors = sorted(counts, key=lambda term: (-counts[term], term))[:max_anchors]
    return Abstraction(" ".join(primary), tuple(anchors))


class CachedAbstractor:
    """Bounded cache for one abstractor version with explicit model and policy binding."""

    def __init__(
        self, inner: Callable[[str], Abstraction] = lexical_abstraction, *, capacity: int = 4096,
    ) -> None:
        if capacity < 1:
            raise ValueError("Cache capacity must be positive")
        self._inner = inner
        self._capacity = capacity
        self._cache: OrderedDict[tuple[str, str, str], Abstraction] = OrderedDict()
        self._lock = RLock()

    def __call__(self, text: str, *, model_id: str, acl_policy_id: str) -> Abstraction:
        if not model_id or not acl_policy_id:
            raise ValueError("Model and access policy identities are required")
        key = (content_digest(text), model_id, acl_policy_id)
        with self._lock:
            if key not in self._cache:
                abstraction = self._inner(text)
                self._cache[key] = abstraction
                if len(self._cache) > self._capacity:
                    self._cache.popitem(last=False)
            self._cache.move_to_end(key)
            return self._cache[key]

    def invalidate_policy(self, acl_policy_id: str) -> None:
        with self._lock:
            for key in tuple(self._cache):
                if key[2] == acl_policy_id:
                    del self._cache[key]


@dataclass(frozen=True, slots=True)
class CueHit:
    entity_id: str
    score: float
    abstraction: Abstraction


class CueIndex:
    """A rebuildable inverted index. Policy IDs come from authenticated knowledge grants."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], dict[str, Abstraction]] = defaultdict(dict)
        self._postings: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(dict)
        self._policy_by_entity: dict[tuple[str, str], str] = {}
        self._lock = RLock()

    def upsert(
        self, namespace_id: str, acl_policy_id: str, entity_id: str, abstraction: Abstraction,
    ) -> None:
        if not namespace_id or not acl_policy_id or not entity_id:
            raise ValueError("Namespace, policy and entity identities are required")
        partition = (namespace_id, acl_policy_id)
        with self._lock:
            self.remove(namespace_id, entity_id)
            self._policy_by_entity[namespace_id, entity_id] = acl_policy_id
            self._entries[partition][entity_id] = abstraction
            for term in abstraction.cue_terms:
                self._postings[partition].setdefault(term, set()).add(entity_id)

    def remove(self, namespace_id: str, entity_id: str) -> None:
        with self._lock:
            policy = self._policy_by_entity.pop((namespace_id, entity_id), None)
            if policy is None:
                return
            partition = (namespace_id, policy)
            abstraction = self._entries[partition].pop(entity_id)
            postings = self._postings[partition]
            for term in abstraction.cue_terms:
                postings[term].remove(entity_id)
                if not postings[term]:
                    del postings[term]
            if not self._entries[partition]:
                del self._entries[partition]
                del self._postings[partition]

    def search(
        self, text: str, *, namespace_id: str, allowed_policy_ids: Iterable[str],
        seed_ids: Iterable[str] = (), limit: int = 20,
    ) -> tuple[CueHit, ...]:
        """Rank cue overlap with the query and with one hop of authorized seed cues."""
        if limit < 1:
            return ()
        partitions = tuple((namespace_id, policy) for policy in sorted(set(allowed_policy_ids)))
        seeds = frozenset(seed_ids)
        words = tokenize(text)
        direct = frozenset((*words, " ".join(words))) - {""}
        with self._lock:
            expanded = {
                term for partition in partitions
                for entity_id in seeds
                if (abstraction := self._entries.get(partition, {}).get(entity_id)) is not None
                for term in abstraction.cue_terms
            } - direct
            hits: list[CueHit] = []
            for partition in partitions:
                postings = self._postings.get(partition, {})
                scores: Counter[str] = Counter()
                for term in sorted(direct):
                    scores.update(postings.get(term, ()))
                for term in sorted(expanded):
                    for entity_id in postings.get(term, ()):
                        scores[entity_id] += 0.5
                hits.extend(
                    CueHit(entity_id, score, self._entries[partition][entity_id])
                    for entity_id, score in scores.items() if entity_id not in seeds
                )
        return tuple(sorted(hits, key=lambda hit: (-hit.score, hit.entity_id))[:limit])
