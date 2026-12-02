"""Whitespace-only display projection for already sanitized authored prose."""
from __future__ import annotations

import re

# Preserve Markdown links, autolinks, and technical tokens containing path or identifier syntax.
_OPAQUE = re.compile(
    r"!?\[[^\[\]\n]*\]\([^()\n]*(?:\([^()\n]*\)[^()\n]*)*\)|<[^<>\n]*>|"
    r"(?<![^\s`<>])[^\s`<>]*[/\\_@][^\s`<>]*"
)
_FENCE = re.compile(r"^(?:[ \t]*>[ \t]?)*[ \t]*(`{3,}|~{3,})(.*)$")
_TICKS = re.compile(r"(?<![\\`])`+")
_SENTENCE = re.compile(
    r"(?<=[a-zа-яё])[.!?](?=[А-ЯЁ][а-яё]+(?:\s|$|[,!?]))|"
    r"(?<=[a-z])[!?](?=[A-Z][a-z]+(?:\s|$|[,!?]))|"
    r"(?<=[a-zа-яё])\.(?=(?:The \w+ (?:is|was|were|has|showed)|"
    r"This (?:is|was|suggests)|Then (?:we|check|compare|repeat)|"
    r"Next (?:step|we|check|compare)|We (?:can|will|should|used)|It (?:is|was))\b|Next,)"
)
_PROSE_WORD = r"(?:[^\W\d_]{2,}|[aAIаАвВиИкКоОсСуУяЯ])"
_PROSE_END = re.compile(rf"(?:^|[^\w./\\@-]){_PROSE_WORD}[:.!?]?$")
_PROSE_START = re.compile(rf"{_PROSE_WORD}(?![\w/\\@-]|\.[\w.])")
_CODE_SENTENCE = re.compile(r"[.!?](?=[A-ZА-ЯЁ][a-zа-яё]+(?:\W|$))")


def _sentences(text: str) -> str:
    parts = []
    start = 0
    for token in _OPAQUE.finditer(text):
        parts += [_SENTENCE.sub(r"\g<0> ", text[start:token.start()]), token[0]]
        start = token.end()
    return "".join(parts) + _SENTENCE.sub(r"\g<0> ", text[start:])


def normalize_prose(text: str) -> str:
    """Space clear boundaries around inline code and between sentences in prose."""
    lines = []
    prose = []
    fence = None
    for line in text.splitlines(keepends=True):
        mark = _FENCE.match(line)
        if not fence and not mark and line.strip() and not line.startswith(("    ", "\t")):
            prose.append(line)
            continue
        if prose:
            lines.append(_inline_prose("".join(prose)))
            prose.clear()
        if fence:
            if mark and mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not mark[2].strip():
                fence = None
        elif mark and (mark[1][0] == "~" or "`" not in mark[2]):
            fence = mark[1]
        elif mark and not line.startswith(("    ", "\t")):
            line = _inline_prose(line)
        lines.append(line)
    if prose:
        lines.append(_inline_prose("".join(prose)))
    return "".join(lines)


def _inline_prose(line: str) -> str:
    # Ignore ticks inside links/paths. An unmatched delimiter leaves the ambiguous remainder alone.
    opaque = iter(_OPAQUE.finditer(line))
    protected = next(opaque, None)
    ticks = []
    pairs = {}
    for tick in _TICKS.finditer(line):
        while protected and protected.end() <= tick.start():
            protected = next(opaque, None)
        if protected and protected.start() <= tick.start() < protected.end():
            continue
        ticks.append(tick)
    ends = {}
    for tick in reversed(ticks):
        width = len(tick[0])
        pairs[tick.start()] = ends.get(width)
        ends[width] = tick.end()
    parts = []
    previous = 0
    for tick in ticks:
        start = tick.start()
        if start < previous:
            continue
        prose = line[previous:start]
        parts.append(_sentences(prose))
        end = pairs.get(start)
        if end is None:
            return "".join(parts) + line[start:]
        if _PROSE_END.search(prose):
            parts.append(" ")
        parts.append(line[start:end])
        if _PROSE_START.match(line, end):
            parts.append(" ")
        elif _CODE_SENTENCE.match(line, end):
            parts.extend((line[end], " "))
            end += 1
        previous = end
    return "".join(parts) + _sentences(line[previous:])


def project_prose_fields(source: dict, fields) -> dict:
    """Copy changed display fields and retain their original text as provenance."""
    originals = {}
    result = dict(source)
    for field in fields:
        original = source.get(field)
        if isinstance(original, str):
            display = normalize_prose(original)
        elif isinstance(original, list):
            display = [normalize_prose(value) if isinstance(value, str) else value
                       for value in original]
        else:
            continue
        if display != original:
            originals[field] = original
            result[field] = display
    if originals:
        result.update(raw_text=originals, display_normalized=True)
    return result
