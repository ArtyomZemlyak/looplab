"""Produce reviewable SKILL.md drafts from currently supported lessons."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json
import re

from looplab_v2.protocol.dto import content_digest, to_wire

from .lessons import DirectionAssessment, ImplementationStatus, Lesson


@dataclass(frozen=True, slots=True)
class SkillDraft:
    name: str
    markdown: str
    source_digest: str
    evidence_refs: tuple[str, ...]
    filename: str = "SKILL.md"


def synthesize_skill(
    name: str, instruction: str, lessons: Iterable[Lesson], *, active_evidence: Iterable[str],
    min_evidence: int = 2,
) -> SkillDraft:
    """Draft one scoped procedure. Its evidence identity can be checked again before publication."""
    if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None or len(name) > 64:
        raise ValueError("Skill names must use lowercase letters, digits and hyphens")
    if not instruction.strip() or len(instruction) > 8000 or min_evidence < 1:
        raise ValueError("A bounded instruction and a positive evidence minimum are required")
    sources = tuple(sorted(lessons, key=lambda lesson: lesson.lesson_id))
    refs = tuple(sorted({ref for lesson in sources for ref in lesson.evidence_refs}))
    if (
        len(refs) < min_evidence or not set(refs) <= set(active_evidence)
        or any(lesson.direction_assessment != DirectionAssessment.SUPPORTED
               or lesson.implementation_status != ImplementationStatus.VALID_IMPL for lesson in sources)
    ):
        raise ValueError("The skill needs active evidence from supported implementations")
    scopes = {content_digest(lesson.applicability_scope) for lesson in sources}
    if len(scopes) != 1:
        raise ValueError("The draft requires a single supported applicability scope")
    scope = json.dumps(to_wire(sources[0].applicability_scope), ensure_ascii=False, sort_keys=True)
    evidence_lines = "\n".join(f"- {json.dumps(ref, ensure_ascii=False)}" for ref in refs)
    description = json.dumps(instruction.strip().splitlines()[0][:240], ensure_ascii=False)
    markdown = (
        f"---\nname: {name}\ndescription: {description}\n---\n\n"
        f"# {name.replace('-', ' ').capitalize()}\n\n"
        f"{instruction.strip()}\n\n## Applicability\n\n{scope}\n\n"
        f"## Evidence\n\n{evidence_lines}\n"
    )
    return SkillDraft(name, markdown, content_digest((markdown, sources)), refs)
