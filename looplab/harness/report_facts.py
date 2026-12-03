"""Canonical cell facts from immutable, content-addressed evaluation artifacts."""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from looplab.core.atomicio import strict_atomic_write_text
from looplab.core.jsonutil import canonical_json, canonical_json_digest, strict_json_loads
from looplab.harness.evidence_edges import EvidenceEdges

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Number = Annotated[float, Field(allow_inf_nan=False)]


class FactCell(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    cell_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,200}$")]
    attempt_id: str | None = None
    artifact_sha256: Digest | None = None
    json_pointer: str | None = None
    metric: Annotated[str, Field(min_length=1)]
    slice: Annotated[str, Field(min_length=1)]
    units: Annotated[str, Field(min_length=1)]
    control: str | None = None
    estimate: Number | None = None
    ci: tuple[Number, Number] | None = None
    holm_family: str | None = None
    role: Literal["blocking", "info"]
    status: Literal["MEASURED", "EXTERNAL_REFERENCE", "UNKNOWN", "NOT_APPLICABLE"]

    @model_validator(mode="after")
    def check_evidence(self):
        numeric = self.status in {"MEASURED", "EXTERNAL_REFERENCE"}
        if numeric and (not self.attempt_id or self.artifact_sha256 is None
                        or self.json_pointer is None or self.estimate is None):
            raise ValueError("numeric facts require an attempt, artifact, pointer and estimate")
        if not numeric and (self.estimate is not None or self.ci is not None):
            raise ValueError("unavailable facts cannot carry numbers")
        if self.ci is not None and self.ci[0] > self.ci[1]:
            raise ValueError("confidence interval endpoints are reversed")
        return self


class FactManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: Literal[1] = 1
    evidence_revision: Annotated[int, Field(ge=0)]
    cells: tuple[FactCell, ...]

    @model_validator(mode="after")
    def check_order(self):
        ids = [cell.cell_id for cell in self.cells]
        if ids != sorted(set(ids)):
            raise ValueError("fact cells must have unique, sorted identities")
        return self

    @property
    def sha256(self) -> str:
        return canonical_json_digest(self.model_dump(mode="json"))

    def readings(self) -> dict:
        return {cell.cell_id: cell.model_dump(mode="json", include={"estimate", "ci", "units", "status"})
                for cell in self.cells}


def _resolve_pointer(document, pointer: str):
    if pointer == "":
        return document
    if not pointer.startswith("/") or re.search(r"~(?![01])", pointer):
        raise ValueError("invalid JSON pointer")
    for token in pointer[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(document, list):
            if not re.fullmatch(r"0|[1-9][0-9]*", token):
                raise ValueError("invalid JSON array index")
            document = document[int(token)]
        elif isinstance(document, dict):
            document = document[token]
        else:
            raise ValueError("JSON pointer traverses a scalar")
    return document


def build_fact_manifest(cells: Iterable[FactCell], *, evidence: EvidenceEdges,
                        expected_revision: int, read_artifact: Callable[[str, str], bytes],
                        destination: Path | None = None) -> FactManifest:
    """Read trusted attempt artifacts under the same evidence fence as publication.

    The resolver supplies bytes for the exact attempt and digest, with the same
    interface for native and imported evidence. A pointer selects a result object
    containing the metric identity and values, including their original units.
    """
    if type(expected_revision) is not int:
        raise ValueError("expected evidence revision required")
    manifest = FactManifest(evidence_revision=expected_revision,
                            cells=tuple(sorted(cells, key=lambda cell: cell.cell_id)))
    documents = {}
    with evidence.fenced_snapshot(expected_revision) as snapshot:
        for cell in manifest.cells:
            if cell.status in {"UNKNOWN", "NOT_APPLICABLE"}:
                continue
            if (snapshot["kinds"].get(cell.attempt_id) != "attempt"
                    or snapshot["kinds"].get(cell.cell_id) != "report_cell"
                    or cell.cell_id in snapshot["status"] or cell.attempt_id in snapshot["status"]):
                raise ValueError(f"{cell.cell_id}: stale or unregistered evidence")
            pending = list(snapshot["dependencies"].get(cell.cell_id, ()))
            ancestors = set()
            while pending:
                subject = pending.pop()
                if subject not in ancestors:
                    ancestors.add(subject)
                    pending.extend(snapshot["dependencies"].get(subject, ()))
            if cell.attempt_id not in ancestors:
                raise ValueError(f"{cell.cell_id}: attempt is not a dependency")
            key = cell.attempt_id, cell.artifact_sha256
            if key not in documents:
                raw = read_artifact(*key)
                if hashlib.sha256(raw).hexdigest() != cell.artifact_sha256:
                    raise ValueError(f"{cell.cell_id}: artifact digest differs")
                try:
                    documents[key] = strict_json_loads(raw)
                except (ValueError, RecursionError) as exc:
                    raise ValueError(f"{cell.cell_id}: artifact JSON is invalid") from exc
            try:
                result = _resolve_pointer(documents[key], cell.json_pointer)
            except (KeyError, IndexError, ValueError) as exc:
                raise ValueError(f"{cell.cell_id}: artifact pointer unavailable") from exc
            fields = ("metric", "slice", "units", "control", "estimate", "ci", "holm_family")
            if not isinstance(result, dict):
                raise ValueError(f"{cell.cell_id}: artifact fact must be an object")
            try:
                normalized = FactCell.model_validate_json(canonical_json({
                    **cell.model_dump(mode="json"), **{name: result.get(name) for name in fields},
                }))
            except ValueError as exc:
                raise ValueError(f"{cell.cell_id}: invalid artifact fact") from exc
            if normalized != cell:
                raise ValueError(f"{cell.cell_id}: artifact fact differs")
        if destination is not None:
            strict_atomic_write_text(destination, manifest.model_dump_json() + "\n")
    return manifest
