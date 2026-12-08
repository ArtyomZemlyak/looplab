"""Code-path activation probes and lightweight, static critic findings."""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import isfinite

from looplab_v2.protocol.dto import (
    AcceptanceReceipt, FrozenDTO, ImplementationAssessment, JSONMap, MeasurementValidity, TaskEnvelope,
    canonical_json, content_digest, to_wire,
)


@dataclass(frozen=True, slots=True)
class ActivationProbe(FrozenDTO):
    attempt_id: str
    ruler: str
    seed: int
    source_digest: str
    config: JSONMap
    logs: str
    metric: float | None
    evidence_ref: str
    validity: MeasurementValidity = MeasurementValidity.NOT_MEASURED


@dataclass(frozen=True, slots=True)
class ActivationResult:
    assessment: ImplementationAssessment
    reason: str
    marker_seen: bool
    control_marker_seen: bool
    sensitivity: float | None = None
    evidence_refs: tuple[str, ...] = ()


def _literal_marker(node: ast.AST, marker: str) -> bool:
    if not isinstance(node, ast.Call) or not node.args:
        return False
    func = node.func
    emitter = (isinstance(func, ast.Name) and func.id == "print") or (
        isinstance(func, ast.Attribute) and func.attr in {"debug", "info", "warning", "error", "critical"}
    )
    return emitter and isinstance(node.args[0], ast.Constant) and node.args[0].value == marker


def _guarded_marker(source: str, marker: str, toggle: str) -> tuple[bool, bool]:
    # Track matching guards along the tree once, including nested branches.
    pending = [(ast.parse(source), False)]
    found = False
    guarded = True
    while pending:
        node, in_guard = pending.pop()
        if _literal_marker(node, marker):
            found = True
            guarded = guarded and in_guard
        if isinstance(node, ast.If):
            references_toggle = any(
                (isinstance(term, ast.Name) and term.id == toggle)
                or (isinstance(term, ast.Attribute) and term.attr == toggle)
                or (isinstance(term, ast.Constant) and term.value == toggle)
                for term in ast.walk(node.test)
            )
            pending.append((node.test, in_guard))
            pending.extend((child, in_guard or references_toggle) for child in (*node.body, *node.orelse))
        else:
            pending.extend((child, in_guard) for child in ast.iter_child_nodes(node))
    return found, found and guarded


def check_activation(
    marker: str, enabled: ActivationProbe, control: ActivationProbe, *,
    toggle: str, python_sources: Mapping[str, str], changed_paths: frozenset[str],
    min_sensitivity: float = 0.0, source_complete: bool = True,
) -> ActivationResult:
    """Check a changed, guarded emitter with a matched one-toggle sensitivity control."""
    if not marker.strip() or len(marker.splitlines()) != 1 or not toggle:
        raise ValueError("A single-line marker and config toggle are required")
    if not isfinite(min_sensitivity) or min_sensitivity < 0:
        raise ValueError("Sensitivity threshold must be finite and nonnegative")
    marker = marker.strip()
    seen = any(line.strip() == marker for line in enabled.logs.splitlines())
    control_seen = any(line.strip() == marker for line in control.logs.splitlines())
    observed = {MeasurementValidity.VALID_OBSERVED, MeasurementValidity.VALID_PROTECTED}
    matched = (
        bool(enabled.attempt_id and control.attempt_id and enabled.ruler and enabled.source_digest)
        and enabled.attempt_id != control.attempt_id
        and (enabled.ruler, enabled.seed, enabled.source_digest) == (control.ruler, control.seed, control.source_digest)
        and enabled.evidence_ref and control.evidence_ref and enabled.evidence_ref != control.evidence_ref
        and enabled.validity in observed and control.validity in observed
        and toggle in enabled.config and toggle in control.config
        and canonical_json(enabled.config[toggle]) != canonical_json(control.config[toggle])
        and canonical_json({key: value for key, value in enabled.config.items() if key != toggle})
        == canonical_json({key: value for key, value in control.config.items() if key != toggle})
    )
    if not matched:
        return ActivationResult(ImplementationAssessment.NOT_CHECKED, "Matched sensitivity control unavailable.",
                                seen, control_seen)
    refs = (enabled.evidence_ref, control.evidence_ref)
    if not source_complete:
        return ActivationResult(ImplementationAssessment.NOT_CHECKED, "Source closure is incomplete.",
                                seen, control_seen, evidence_refs=refs)
    try:
        emitters = [(path, guarded) for path, source in sorted(python_sources.items())
                    for present, guarded in (_guarded_marker(source, marker, toggle),) if present]
    except (SyntaxError, ValueError):
        return ActivationResult(ImplementationAssessment.NOT_CHECKED, "Source could not be inspected.",
                                seen, control_seen, evidence_refs=refs)
    if (not emitters or not all(guarded for _, guarded in emitters)
            or not any(path in changed_paths for path, _ in emitters)):
        return ActivationResult(ImplementationAssessment.NOT_CHECKED, "Changed guarded emitter is unverified.",
                                seen, control_seen, evidence_refs=refs)

    if any(type(value) not in (int, float) or not isfinite(value) for value in (enabled.metric, control.metric)):
        return ActivationResult(ImplementationAssessment.NOT_CHECKED, "Matched output measurements are missing.",
                                seen, control_seen, evidence_refs=refs)
    sensitivity = abs(enabled.metric - control.metric)
    if not isfinite(sensitivity):
        return ActivationResult(ImplementationAssessment.NOT_CHECKED, "Output difference is not finite.",
                                seen, control_seen, evidence_refs=refs)
    if seen and not control_seen and sensitivity > min_sensitivity:
        return ActivationResult(ImplementationAssessment.CLEAN, "Guarded path and sensitivity observed.",
                                seen, control_seen, sensitivity, refs)
    if not seen and not control_seen and sensitivity <= min_sensitivity:
        return ActivationResult(
            ImplementationAssessment.INERT_PATH, "Declared path was absent with no measured sensitivity.",
            seen, control_seen, sensitivity, refs,
        )
    return ActivationResult(ImplementationAssessment.NOT_CHECKED, "Marker and sensitivity evidence disagree.",
                            seen, control_seen, sensitivity, refs)


@dataclass(frozen=True, slots=True)
class ActivationInput(FrozenDTO):
    marker: str
    enabled: ActivationProbe
    control: ActivationProbe
    toggle: str
    python_sources: Mapping[str, str]
    changed_paths: tuple[str, ...]
    min_sensitivity: float = 0.0
    source_complete: bool = True


class ActivationBlade:
    """Run an activation check over attempt-bound observations loaded by the host."""

    def __init__(self, load: Callable[[TaskEnvelope], ActivationInput | None]) -> None:
        self._load = load

    def run(self, envelope: TaskEnvelope) -> AcceptanceReceipt:
        inputs = self._load(envelope)
        if inputs is None or envelope.context.get("attempt_id", envelope.context.get("subject_id")) != (
            inputs.enabled.attempt_id
        ):
            return AcceptanceReceipt(False, needs_backfill=True, reason="Current activation inputs unavailable.")
        result = check_activation(
            inputs.marker, inputs.enabled, inputs.control, toggle=inputs.toggle,
            python_sources=inputs.python_sources, changed_paths=frozenset(inputs.changed_paths),
            min_sensitivity=inputs.min_sensitivity, source_complete=inputs.source_complete,
        )
        return AcceptanceReceipt(
            result.assessment == ImplementationAssessment.CLEAN,
            "activation-review:" + content_digest((envelope, result)),
            needs_backfill=result.assessment == ImplementationAssessment.NOT_CHECKED, reason=result.reason,
            payload={"activation": to_wire(result), "input_digest": envelope.input_digest,
                     "protocol_rev": envelope.protocol_rev},
        )


@dataclass(frozen=True, slots=True)
class CriticFinding:
    code: str
    detail: str
    line: int | None = None
    advisory: bool = True


def critic_check(
    source: str, *, metric_key: str = "metric", changed_parameters: tuple[str, ...] = (),
) -> tuple[CriticFinding, ...]:
    """Flag syntax, vacuous code, literal metric output, and unreferenced parameters."""
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        return (CriticFinding("syntax_error", error.msg, error.lineno),)
    findings = []
    if not any(not isinstance(node, ast.Pass) and not (
        isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    ) for node in tree.body):
        findings.append(CriticFinding("stub", "Source contains no executable statements."))

    output_dicts: set[ast.Dict] = set()
    for node in ast.walk(tree):
        output = ()
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict):
            output = (node.value,)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
            output = tuple(argument for argument in node.args if isinstance(argument, ast.Dict))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and (
            isinstance(node.func.value, ast.Name) and node.func.value.id == "json"
            and node.func.attr in {"dump", "dumps"}
        ):
            output = tuple(argument for argument in node.args[:1] if isinstance(argument, ast.Dict))
        output_dicts.update(output)
    for output in sorted(output_dicts, key=lambda node: (node.lineno, node.col_offset)):
        for key, value in zip(output.keys, output.values, strict=True):
            literal = value.operand if isinstance(value, ast.UnaryOp) and isinstance(
                value.op, (ast.UAdd, ast.USub),
            ) else value
            if (isinstance(key, ast.Constant) and key.value == metric_key
                    and isinstance(literal, ast.Constant) and type(literal.value) in (int, float)):
                findings.append(CriticFinding("literal_metric", "A numeric metric literal is sent to output.",
                                              value.lineno))

    referenced = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
                  and isinstance(node.ctx, ast.Load)}
    referenced.update(node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                      and isinstance(node.ctx, ast.Load))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
            and isinstance(node.ctx, ast.Load) and isinstance(node.slice.value, str)
        ):
            referenced.add(node.slice.value)
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
            and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
        ):
            referenced.add(node.args[0].value)
    for parameter in sorted(set(changed_parameters) - referenced):
        findings.append(CriticFinding("parameter_unreferenced", f"No static read found for {parameter}."))
    return tuple(findings)
