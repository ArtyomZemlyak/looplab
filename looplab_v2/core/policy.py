"""Deterministic admission rules and the closed blocking condition language."""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from math import isfinite
import operator

from looplab_v2.protocol.dto import Budget, Guard, IsolationAttestation, IsolationContour, content_digest
from looplab_v2.protocol.errors import ErrorCode, ProtocolError, refuse_admission


_ALLOWED_NAMES = frozenset({
    "estimated_device_hours", "estimated_usd", "accelerator_count", "isolation_tier",
    "inferential_tier", "provenance_level", "attempt_kind", "domain", "preset", "is_lockbox", "stage_role",
})
_COMPARISONS = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
    ast.Gt: operator.gt, ast.GtE: operator.ge, ast.In: lambda left, right: left in right,
    ast.NotIn: lambda left, right: left not in right,
}
_ISOLATION_CAPABILITIES = frozenset({
    "label_confidentiality", "scorer_integrity", "journal_integrity", "process_containment",
    "device_exclusivity", "network_containment", "credential_isolation", "durability",
})


@dataclass(frozen=True, slots=True)
class Preset:
    prefetch_depth: int
    isolation_minimum: IsolationContour


PRESETS = {
    "classic-ml-fast": Preset(0, IsolationContour.L0),
    "heavy-gpu-ddp": Preset(2, IsolationContour.L0),
}


def _safe_scalar(value: object) -> bool:
    return type(value) in (str, bool, int) or type(value) is float and isfinite(value)


def compile_blocking_if(expression: str) -> Callable[[Mapping[str, object]], bool]:
    """Compile a bounded expression to a callable over an ordinary scalar context."""
    if type(expression) is not str or len(expression) > 1024:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid blocking condition")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except (SyntaxError, ValueError, RecursionError):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid blocking condition syntax") from None
    if sum(1 for _ in ast.walk(tree)) > 128:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Blocking condition exceeds its complexity limit")
    names: set[str] = set()

    def bind(node: ast.expr) -> Callable:
        if isinstance(node, ast.Name) and node.id in _ALLOWED_NAMES:
            names.add(node.id)
            return operator.itemgetter(node.id)
        if isinstance(node, ast.Constant) and _safe_scalar(node.value):
            return lambda context: node.value
        if isinstance(node, (ast.List, ast.Tuple)) and all(
            isinstance(item, ast.Constant) and _safe_scalar(item.value) for item in node.elts
        ):
            values = tuple(item.value for item in node.elts)
            return lambda context: values
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            operand = bind(node.operand)
            return lambda context: not operand(context)
        if isinstance(node, ast.BoolOp) and type(node.op) in (ast.And, ast.Or):
            terms = tuple(bind(term) for term in node.values)
            aggregate = all if isinstance(node.op, ast.And) else any
            return lambda context: aggregate(term(context) for term in terms)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _COMPARISONS:
            compare = _COMPARISONS[type(node.ops[0])]
            left, right = bind(node.left), bind(node.comparators[0])
            return lambda context: compare(left(context), right(context))
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Forbidden syntax or identifier in blocking condition")

    predicate = bind(tree.body)
    required = tuple(sorted(names))

    def test(context: Mapping[str, object]) -> bool:
        try:
            values = {name: context[name] for name in required}
            if not all(_safe_scalar(value) for value in values.values()):
                raise TypeError
            return bool(predicate(values))
        except (KeyError, TypeError):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid context for blocking condition") from None

    return test


def evaluate_blocking_if(expression: str, context: Mapping[str, object]) -> bool:
    return compile_blocking_if(expression)(context)


def is_blocking(enforcement: str, context: Mapping[str, object]) -> bool:
    if enforcement in {"off", "async", "advisory"}:
        return False
    if enforcement == "blocking":
        return True
    # The outer grammar accepts exactly one quoted literal containing the condition.
    prefix = "blocking_if("
    if enforcement.startswith(prefix) and enforcement.endswith(")") and len(enforcement) <= 4096:
        try:
            quoted = ast.parse(enforcement[len(prefix):-1].strip(), mode="eval").body
        except (SyntaxError, ValueError, RecursionError):
            quoted = None
        if isinstance(quoted, ast.Constant) and type(quoted.value) is str:
            return evaluate_blocking_if(quoted.value, context)
    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid blade enforcement")


def validate_isolation_capabilities(required: tuple[str, ...]) -> None:
    if not set(required) <= _ISOLATION_CAPABILITIES:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Unknown isolation capability")


def qualifies_isolation(
    attestation: IsolationAttestation, contour: IsolationContour, required: tuple[str, ...],
) -> bool:
    validate_isolation_capabilities(required)
    return (
        (contour == IsolationContour.L0 or attestation.contour == contour)
        and bool(attestation.evidence_ref)
        and all(getattr(attestation, capability) is True for capability in required)
    )


def reserve_budget(budget: Budget, device_hours: float, usd: float, study_id: str) -> None:
    if budget.device_hours_cap is not None and (
        budget.device_hours_spent + budget.device_hours_reserved + device_hours > budget.device_hours_cap
    ):
        raise refuse_admission("device_hours_cap", study_id, "Device-hour budget is exhausted")
    if budget.usd_cap is not None and budget.usd_spent + budget.usd_reserved + usd > budget.usd_cap:
        raise refuse_admission("usd_cap", study_id, "Spend budget is exhausted")


class KillList:
    """Track independent scientific strikes within one namespace, domain, and scope."""

    @staticmethod
    def matching(
        guards: tuple[Guard, ...], namespace_id: str, domain: str, scope: str, fingerprint: str,
    ) -> Guard | None:
        return next((
            guard for guard in guards
            if (guard.namespace_id, guard.domain_id, guard.scope_key, guard.fingerprint)
            == (namespace_id, domain, scope, fingerprint)
            and guard.active and guard.guard_kind in {"KILL_LIST_BAN", "EXACT_REPEAT_BLOCK"}
        ), None)

    @staticmethod
    def strike(
        guards: tuple[Guard, ...], namespace_id: str, domain: str, scope: str,
        fingerprint: str, evidence_ref: str,
    ) -> Guard:
        guard_id = "kill:" + content_digest((namespace_id, domain, scope, fingerprint))
        previous = next((guard for guard in guards if guard.guard_id == guard_id), None)
        if previous is None:
            previous = Guard(guard_id, namespace_id, domain, scope, "KILL_LIST_BAN", fingerprint, active=False)
        if not evidence_ref:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "A strike requires an evidence reference")
        if evidence_ref in previous.evidence_refs:
            return previous
        return replace(previous, evidence_refs=(*previous.evidence_refs, evidence_ref),
                       strikes=previous.strikes + 1, active=previous.strikes + 1 >= 3)
