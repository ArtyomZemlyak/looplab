"""Deterministic admission rules and the closed blocking condition language."""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from math import isfinite
import operator
import re
import shlex
from typing import Any

from looplab.protocol import dto as d
from looplab.protocol.dto import Budget, Guard, IsolationAttestation, IsolationContour, content_digest
from looplab.protocol.errors import ErrorCode, ProtocolError, refuse_admission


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
        raise refuse_admission(
            "device_hours_cap",
            study_id,
            f"Device-hour budget is exhausted (spent={budget.device_hours_spent:.2f}h + "
            f"reserved={budget.device_hours_reserved:.2f}h + requested={device_hours:.2f}h > "
            f"cap={budget.device_hours_cap:.2f}h)",
        )
    if budget.usd_cap is not None and budget.usd_spent + budget.usd_reserved + usd > budget.usd_cap:
        raise refuse_admission(
            "usd_cap",
            study_id,
            f"Spend budget is exhausted (spent={budget.usd_spent:.2f} + "
            f"reserved={budget.usd_reserved:.2f} + requested={usd:.2f} > cap={budget.usd_cap:.2f})",
        )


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


_STRATEGY_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\Z")
_FORBIDDEN_STRATEGY_NAMES = frozenset({
    "__import__", "__builtins__", "__class__", "__bases__", "__subclasses__", "__globals__",
    "eval", "exec", "compile", "open", "getattr", "setattr", "delattr", "globals", "locals", "vars",
})
_STRATEGY_BINOPS: dict[type[ast.operator], Callable[[float, float], float | None]] = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: (a / b) if b != 0 else None,
}
_STRATEGY_COMPARISONS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda left, right: left in right,
    ast.NotIn: lambda left, right: left not in right,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}


def _safe_strategy_value(value: object) -> bool:
    return (
        value is None
        or type(value) in (str, bool, int)
        or (type(value) is float and isfinite(value))
    )


def _is_finite_num(value: object) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def _resolve_dotted(context: Mapping[str, object], parts: tuple[str, ...]) -> object:
    current: object = context
    for index, part in enumerate(parts):
        if isinstance(current, Mapping):
            if part in current:
                current = current[part]
                continue
            if index == 0 and ".".join(parts) in current:
                return current[".".join(parts)]
            return None
        return None
    return current if _safe_strategy_value(current) else None


def _compare_strategy_values(op_type: type[ast.cmpop], left: object, right: object) -> bool:
    if op_type in (ast.Is, ast.IsNot):
        return _STRATEGY_COMPARISONS[op_type](left, right)
    if op_type in (ast.Eq, ast.NotEq):
        if left is None or right is None:
            return (left is right) if op_type is ast.Eq else (left is not right)
        if type(left) is bool or type(right) is bool:
            eq = type(left) is bool and type(right) is bool and left == right
            return eq if op_type is ast.Eq else not eq
        return bool(_STRATEGY_COMPARISONS[op_type](left, right))
    if op_type in (ast.In, ast.NotIn):
        if not isinstance(right, tuple):
            return False
        found = any(_compare_strategy_values(ast.Eq, left, item) for item in right)
        return found if op_type is ast.In else not found
    # Ordered comparisons strictly refuse None/unmeasured values (never coerce None -> 0.0).
    if left is None or right is None:
        return False
    if _is_finite_num(left) and _is_finite_num(right):
        return bool(_STRATEGY_COMPARISONS[op_type](left, right))
    if type(left) is str and type(right) is str:
        return bool(_STRATEGY_COMPARISONS[op_type](left, right))
    return False


def _extract_ast_path(node: ast.expr) -> tuple[str, ...] | None:
    parts: list[str] = []
    current: ast.expr = node
    while isinstance(current, (ast.Attribute, ast.Subscript)):
        if isinstance(current, ast.Attribute):
            if not _STRATEGY_IDENTIFIER.fullmatch(current.attr) or current.attr in _FORBIDDEN_STRATEGY_NAMES:
                return None
            parts.append(current.attr)
            current = current.value
        else:
            sl = current.slice
            if (
                not isinstance(sl, ast.Constant)
                or type(sl.value) is not str
                or not sl.value.strip()
                or len(sl.value) > 96
                or sl.value.startswith("_")
                or "\0" in sl.value
                or sl.value in _FORBIDDEN_STRATEGY_NAMES
            ):
                return None
            parts.append(sl.value)
            current = current.value
    if isinstance(current, ast.Name):
        if not _STRATEGY_IDENTIFIER.fullmatch(current.id) or current.id in _FORBIDDEN_STRATEGY_NAMES:
            return None
        parts.append(current.id)
        parts.reverse()
        if len(parts) > 4:
            return None
        return tuple(parts)
    return None


def _extract_predicate_paths(expression: str) -> tuple[tuple[str, ...], ...]:
    """Extract all distinct referenced context paths in AST order after validating predicate syntax."""
    compile_strategy_predicate(expression)
    tree = ast.parse(expression.strip(), mode="eval")
    found: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()

    def _walk_paths(node: ast.AST) -> None:
        if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
            path = _extract_ast_path(node)
            if path is not None:
                if path not in seen:
                    seen.add(path)
                    found.append(path)
                return
        for child in ast.iter_child_nodes(node):
            _walk_paths(child)

    _walk_paths(tree.body)
    return tuple(found)


def compile_strategy_predicate(expression: str) -> Callable[[Mapping[str, object]], bool]:
    """Compile a declarative strategy predicate using a closed, side-effect-free AST subset."""
    if type(expression) is not str or not expression.strip() or len(expression) > 1024:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid strategy predicate expression")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except (SyntaxError, ValueError, RecursionError):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid strategy predicate syntax") from None
    if sum(1 for _ in ast.walk(tree)) > 160:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Strategy predicate exceeds its complexity limit")

    def bind(node: ast.expr) -> Callable[[Mapping[str, object]], object]:
        if isinstance(node, ast.Constant) and _safe_strategy_value(node.value):
            const_val = node.value
            return lambda _ctx: const_val
        if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
            path = _extract_ast_path(node)
            if path is None:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Forbidden identifier in strategy predicate")
            return lambda ctx, p=path: _resolve_dotted(ctx, p)
        if isinstance(node, (ast.List, ast.Tuple)):
            if len(node.elts) > 64 or not all(
                isinstance(item, ast.Constant) and _safe_strategy_value(item.value) for item in node.elts
            ):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Strategy predicate collections must hold constants")
            values = tuple(item.value for item in node.elts)
            return lambda _ctx, vals=values: vals
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not):
                operand = bind(node.operand)
                return lambda ctx: not bool(operand(ctx))
            if isinstance(node.op, (ast.USub, ast.UAdd)):
                operand = bind(node.operand)
                neg = isinstance(node.op, ast.USub)

                def _unary_num(ctx: Mapping[str, object]) -> object:
                    val = operand(ctx)
                    if not _is_finite_num(val):
                        return None
                    return -val if neg else +val

                return _unary_num
        if isinstance(node, ast.BinOp) and type(node.op) in _STRATEGY_BINOPS:
            left_fn = bind(node.left)
            right_fn = bind(node.right)
            op_fn = _STRATEGY_BINOPS[type(node.op)]

            def _binop(ctx: Mapping[str, object]) -> object:
                lv, rv = left_fn(ctx), right_fn(ctx)
                if not (_is_finite_num(lv) and _is_finite_num(rv)):
                    return None
                try:
                    res = op_fn(lv, rv)
                except OverflowError:
                    return None
                return res if (res is not None and _is_finite_num(res)) else None

            return _binop
        if isinstance(node, ast.BoolOp) and type(node.op) in (ast.And, ast.Or):
            terms = tuple(bind(term) for term in node.values)
            is_and = isinstance(node.op, ast.And)
            return lambda ctx: all(bool(t(ctx)) for t in terms) if is_and else any(bool(t(ctx)) for t in terms)
        if isinstance(node, ast.Compare) and all(type(op) in _STRATEGY_COMPARISONS for op in node.ops):
            left_fn = bind(node.left)
            ops = tuple(type(op) for op in node.ops)
            comps = tuple(bind(comp) for comp in node.comparators)

            def _compare(ctx: Mapping[str, object]) -> bool:
                prev = left_fn(ctx)
                for op_type, comp_fn in zip(ops, comps, strict=True):
                    nxt = comp_fn(ctx)
                    if not _compare_strategy_values(op_type, prev, nxt):
                        return False
                    prev = nxt
                return True

            return _compare
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Forbidden syntax in strategy predicate")

    compiled = bind(tree.body)
    return lambda context: bool(compiled(context))


def evaluate_strategy_predicate(expression: str, context: Mapping[str, object]) -> bool:
    """Compile and evaluate a declarative strategy predicate over a candidate context."""
    return compile_strategy_predicate(expression)(context)


def _normalize_gate_blocks(gate_spec: Mapping[str, object]) -> tuple[dict[str, object], ...]:
    if not isinstance(gate_spec, Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Gate specification must be a mapping")
    raw_blocks = gate_spec.get("blocks")
    raw_checks = gate_spec.get("checks") if gate_spec.get("checks") is not None else gate_spec.get("clauses")
    if raw_blocks is None and raw_checks is not None:
        raw_blocks = [{"id": "default", "label": str(gate_spec.get("label") or "Default"), "checks": raw_checks}]
    if not isinstance(raw_blocks, (list, tuple)) or not raw_blocks or len(raw_blocks) > 64:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Gate specification requires 1..64 blocks or clauses")
    blocks: list[dict[str, object]] = []
    seen_blocks: set[str] = set()
    seen_checks: set[str] = set()
    for b_item in raw_blocks:
        if not isinstance(b_item, Mapping):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Each gate block must be a mapping")
        bid = str(b_item.get("id") or "").strip()
        if not bid or len(bid) > 96 or bid in seen_blocks:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Invalid or duplicate gate block ID {bid!r}")
        seen_blocks.add(bid)
        checks_in = b_item.get("checks") if b_item.get("checks") is not None else b_item.get("clauses")
        if not isinstance(checks_in, (list, tuple)) or not checks_in or len(checks_in) > 128:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Gate block {bid!r} requires 1..128 checks")
        norm_checks: list[dict[str, object]] = []
        for c_item in checks_in:
            if not isinstance(c_item, Mapping):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Check in block {bid!r} must be a mapping")
            cid = str(c_item.get("id") or "").strip()
            expr = c_item.get("expr") if c_item.get("expr") is not None else c_item.get("predicate")
            if not cid or len(cid) > 96 or cid in seen_checks or not isinstance(expr, str) or not expr.strip():
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Invalid or duplicate gate check {cid!r}")
            seen_checks.add(cid)
            compile_strategy_predicate(expr)
            req = c_item.get("required", True)
            if type(req) is not bool:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Gate check {cid!r} 'required' must be a boolean")
            raw_req_metrics = c_item.get("required_metrics", ())
            if not isinstance(raw_req_metrics, (list, tuple)) or any(
                not isinstance(m, str) or not m.strip() for m in raw_req_metrics
            ):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Gate check {cid!r} invalid required_metrics")
            req_base = c_item.get("require_baseline", False)
            if type(req_base) is not bool:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Gate check {cid!r} 'require_baseline' must be boolean")
            norm_checks.append({
                "id": cid,
                "label": str(c_item.get("label") or cid),
                "expr": expr.strip(),
                "required": req,
                "required_metrics": tuple(m.strip() for m in raw_req_metrics),
                "require_baseline": req_base,
            })
        blocks.append({
            "id": bid,
            "label": str(b_item.get("label") or bid),
            "checks": tuple(norm_checks),
        })
    return tuple(blocks)


def validate_gate_spec(gate_spec: Mapping[str, object]) -> None:
    """Validate structure and compile-check every AST expression in a gate specification."""
    if not isinstance(gate_spec, Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Gate specification must be a mapping")
    req_valid = gate_spec.get("require_valid_measurement", True)
    if type(req_valid) is not bool:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "require_valid_measurement must be a boolean")
    _normalize_gate_blocks(gate_spec)


def evaluate_gate_spec(
    gate_spec: Mapping[str, object],
    metrics: Mapping[str, object] | None = None,
    *,
    candidate_metrics: Mapping[str, object] | None = None,
    control_metrics: Mapping[str, object] | None = None,
    baseline_metrics: Mapping[str, object] | None = None,
    measurement_validity: str = "VALID_OBSERVED",
    stage_metrics: Mapping[str, Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Deterministically evaluate a multi-block gate into PASS / FAIL / MISSING (None is never coerced to 0.0)."""
    validate_gate_spec(gate_spec)
    blocks_spec = _normalize_gate_blocks(gate_spec)
    gate_id = str(gate_spec.get("id") or gate_spec.get("gate_id") or "default").strip() or "default"
    require_valid = bool(gate_spec.get("require_valid_measurement", True))

    eff_metrics = candidate_metrics if candidate_metrics is not None else metrics
    eff_ctrl = baseline_metrics if baseline_metrics is not None else control_metrics

    clean_metrics: dict[str, object] = {}
    for k, v in (eff_metrics or {}).items():
        if v is not None and _safe_strategy_value(v):
            clean_metrics[str(k)] = v
    clean_ctrl: dict[str, object] = {}
    for k, v in (eff_ctrl or {}).items():
        if v is not None and _safe_strategy_value(v):
            clean_ctrl[str(k)] = v
    clean_delta: dict[str, float] = {}
    for k, mv in clean_metrics.items():
        cv = clean_ctrl.get(k)
        if _is_finite_num(mv) and _is_finite_num(cv):
            diff = float(mv) - float(cv)
            if isfinite(diff):
                clean_delta[k] = diff
    clean_stages: dict[str, dict[str, object]] = {}
    for sid, smap in (stage_metrics or {}).items():
        if isinstance(smap, Mapping):
            clean_stages[str(sid)] = {
                str(mk): mv for mk, mv in smap.items() if mv is not None and _safe_strategy_value(mv)
            }

    validity_str = str(measurement_validity or "NOT_MEASURED")
    is_valid = validity_str in {"VALID_OBSERVED", "VALID_PROTECTED"}
    validity_ok = (not require_valid) or is_valid
    context: dict[str, object] = {
        "metrics": clean_metrics,
        "ctrl": clean_ctrl,
        "baseline": clean_ctrl,
        "delta": clean_delta,
        "deltas": clean_delta,
        "stages": clean_stages,
        "measurement_validity": validity_str,
        "is_valid": is_valid,
    }

    required_check_ids: list[str] = []
    computed_checks: dict[str, dict[str, object]] = {}
    if require_valid:
        required_check_ids.append("measurement_validity")
        val_status = "PASS" if is_valid else ("MISSING" if validity_str == "NOT_MEASURED" else "FAIL")
        computed_checks["measurement_validity"] = {
            "id": "measurement_validity",
            "block": "_trust",
            "expr": "measurement_validity in ('VALID_OBSERVED', 'VALID_PROTECTED')",
            "predicate": "measurement_validity in ('VALID_OBSERVED', 'VALID_PROTECTED')",
            "required": True,
            "status": val_status,
            "observed": {"measurement_validity": validity_str},
            "missing_keys": ["measurement_validity"] if val_status == "MISSING" else [],
            "reason": "ok" if val_status == "PASS" else f"measurement_validity={validity_str}",
        }

    block_reports: list[dict[str, object]] = []
    flat_clauses: list[dict[str, object]] = []
    checks_passed = 0
    checks_failed = 0
    checks_missing = 0
    checks_total = 0
    req_clause_pass = req_clause_fail = req_clause_miss = req_clause_total = 0
    opt_clause_pass = opt_clause_fail = opt_clause_miss = opt_clause_total = 0
    has_named_layer_a = False
    has_named_layer_b = False
    named_a_pass = named_a_fail = named_a_miss = named_a_total = 0
    named_b_pass = named_b_fail = named_b_miss = named_b_total = 0

    for block in blocks_spec:
        bid = str(block["id"])
        blabel = str(block["label"])
        b_checks: list[dict[str, object]] = []
        b_pass = b_fail = b_miss = 0
        req_fail = req_miss = 0
        b_req_total = b_opt_total = 0
        for check in block["checks"]:  # type: ignore[union-attr]
            cid = str(check["id"])
            expr = str(check["expr"])
            req = bool(check["required"])
            req_metrics: tuple[str, ...] = check.get("required_metrics", ())  # type: ignore[assignment]
            req_base = bool(check.get("require_baseline", False))
            if req:
                required_check_ids.append(cid)
                b_req_total += 1
                req_clause_total += 1
            else:
                b_opt_total += 1
                opt_clause_total += 1
            paths = _extract_predicate_paths(expr)
            observed: dict[str, object] = {}
            missing_keys: list[str] = []
            if req_base and not clean_ctrl:
                missing_keys.append("baseline")
            for rm in req_metrics:
                if rm not in clean_metrics:
                    missing_keys.append(f"metrics.{rm}")
                if req_base and rm not in clean_ctrl:
                    missing_keys.append(f"baseline.{rm}")
            for p in paths:
                key_label = ".".join(p)
                val = _resolve_dotted(context, p)
                observed[key_label] = val
                if val is None and key_label not in missing_keys:
                    missing_keys.append(key_label)
            reason_str = "ok"
            if missing_keys:
                status = "MISSING"
                reason_str = f"missing: {', '.join(missing_keys)}"
                b_miss += 1
                checks_missing += 1
                if req:
                    req_miss += 1
                    req_clause_miss += 1
                else:
                    opt_clause_miss += 1
            else:
                passed = compile_strategy_predicate(expr)(context)
                if passed:
                    status = "PASS"
                    b_pass += 1
                    checks_passed += 1
                    if req:
                        req_clause_pass += 1
                    else:
                        opt_clause_pass += 1
                else:
                    status = "FAIL"
                    reason_str = f"predicate false ({observed})"
                    b_fail += 1
                    checks_failed += 1
                    if req:
                        req_fail += 1
                        req_clause_fail += 1
                    else:
                        opt_clause_fail += 1
            checks_total += 1
            c_row: dict[str, object] = {
                "id": cid,
                "label": str(check["label"]),
                "block": bid,
                "expr": expr,
                "predicate": expr,
                "required": req,
                "status": status,
                "observed": observed,
                "missing_keys": missing_keys,
                "reason": reason_str,
            }
            b_checks.append(c_row)
            flat_clauses.append(c_row)
            computed_checks[cid] = c_row
        if req_fail > 0:
            b_status = "FAIL"
        elif req_miss > 0:
            b_status = "MISSING"
        else:
            b_status = "PASS"
        bid_low = bid.lower()
        if bid_low.startswith("layer_a"):
            has_named_layer_a = True
            named_a_pass += b_pass
            named_a_fail += b_fail
            named_a_miss += b_miss
            named_a_total += len(b_checks)
        elif bid_low.startswith("layer_b"):
            has_named_layer_b = True
            named_b_pass += b_pass
            named_b_fail += b_fail
            named_b_miss += b_miss
            named_b_total += len(b_checks)
        block_reports.append({
            "id": bid,
            "label": blabel,
            "status": b_status,
            "passed_count": b_pass,
            "failed_count": b_fail,
            "missing_count": b_miss,
            "total_count": len(b_checks),
            "required_count": b_req_total,
            "optional_count": b_opt_total,
            "non_blocking": b_req_total == 0 and b_opt_total > 0,
            "checks": b_checks,
        })

    layer_a_pass = named_a_pass if has_named_layer_a else req_clause_pass
    layer_a_fail = named_a_fail if has_named_layer_a else req_clause_fail
    layer_a_miss = named_a_miss if has_named_layer_a else req_clause_miss
    layer_a_total = named_a_total if has_named_layer_a else req_clause_total
    layer_b_pass = named_b_pass if has_named_layer_b else opt_clause_pass
    layer_b_fail = named_b_fail if has_named_layer_b else opt_clause_fail
    layer_b_miss = named_b_miss if has_named_layer_b else opt_clause_miss
    layer_b_total = named_b_total if has_named_layer_b else opt_clause_total

    blocks_passed = sum(1 for b in block_reports if b["status"] == "PASS")
    blocks_total = len(block_reports)
    has_req_fail = any(
        computed_checks[cid]["status"] == "FAIL" for cid in required_check_ids
    )
    has_req_missing = any(
        computed_checks[cid]["status"] == "MISSING" for cid in required_check_ids
    )
    overall_pass = validity_ok and not has_req_fail and not has_req_missing
    if overall_pass:
        overall_status = "PASS"
        recommended = "GO"
    elif has_req_fail:
        overall_status = "FAIL"
        recommended = "REVIEW_FAIL"
    else:
        overall_status = "MISSING"
        recommended = "INCOMPLETE"

    input_digest = content_digest({
        "gate_id": gate_id,
        "measurement_validity": validity_str,
        "metrics": clean_metrics,
        "ctrl": clean_ctrl,
        "stages": clean_stages,
        "required_check_ids": required_check_ids,
    })
    return {
        "schema": "looplab.gate_receipt/v1",
        "gate_id": gate_id,
        "status": overall_status,
        "description": str(gate_spec.get("description") or ""),
        "input_digest": input_digest,
        "measurement_validity": validity_str,
        "require_valid_measurement": require_valid,
        "validity_ok": validity_ok,
        "required_check_ids": required_check_ids,
        "computed_checks": computed_checks,
        "clauses": flat_clauses,
        "blocks": block_reports,
        "blocks_passed": blocks_passed,
        "blocks_total": blocks_total,
        "checks_passed": checks_passed,
        "checks_failed": checks_failed,
        "checks_missing": checks_missing,
        "checks_total": checks_total,
        "passed_count": checks_passed,
        "failed_count": checks_failed,
        "missing_count": checks_missing,
        "required_passed": req_clause_pass,
        "required_failed": req_clause_fail,
        "required_missing": req_clause_miss,
        "required_total": req_clause_total,
        "optional_passed": opt_clause_pass,
        "optional_failed": opt_clause_fail,
        "optional_missing": opt_clause_miss,
        "optional_total": opt_clause_total,
        "layer_a_passed": layer_a_pass,
        "layer_a_failed": layer_a_fail,
        "layer_a_missing": layer_a_miss,
        "layer_a_total": layer_a_total,
        "layer_b_passed": layer_b_pass,
        "layer_b_failed": layer_b_fail,
        "layer_b_missing": layer_b_miss,
        "layer_b_total": layer_b_total,
        "overall_pass": overall_pass,
        "recommended_decision": recommended,
    }


def validate_strategy_predicates(strategy: Mapping[str, object] | None) -> None:
    """Compile-check every AST predicate declared inside an experiment_strategy mapping."""
    if not strategy:
        return
    for key in ("promote_if", "stack_if", "kill_if"):
        expr = strategy.get(key)
        if expr is not None:
            compile_strategy_predicate(str(expr))
    for tier in strategy.get("tiers") or ():
        if isinstance(tier, Mapping):
            for key in ("promote_if", "stack_if", "kill_if"):
                expr = tier.get(key)
                if expr is not None:
                    compile_strategy_predicate(str(expr))
    for edge in strategy.get("transitions") or ():
        if isinstance(edge, Mapping) and edge.get("when") is not None:
            compile_strategy_predicate(str(edge["when"]))
    for obj in strategy.get("pareto_objectives") or ():
        if isinstance(obj, Mapping) and obj.get("constraint") is not None:
            compile_strategy_predicate(str(obj["constraint"]))
    if strategy.get("gate_spec") is not None:
        raw_gate = strategy["gate_spec"]
        if not isinstance(raw_gate, Mapping):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "experiment_strategy.gate_spec must be a mapping")
        validate_gate_spec(raw_gate)


def _pareto_frontier(
    candidates: Sequence[Mapping[str, object]], objectives: Sequence[Mapping[str, object]],
) -> list[str]:
    """Compute the deterministic non-dominated frontier over finite measured objective vectors."""
    eligible: list[tuple[str, tuple[float, ...]]] = []
    for row in candidates:
        cand_id = str(row.get("id", ""))
        if not cand_id:
            continue
        metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
        vec: list[float] = []
        valid = True
        for obj in objectives:
            constraint = obj.get("constraint")
            if isinstance(constraint, str) and not evaluate_strategy_predicate(constraint, row):
                valid = False
                break
            metric_name = str(obj["metric"])
            val = metrics.get(metric_name) if isinstance(metrics, Mapping) else None
            if val is None and metric_name in row:
                val = row[metric_name]
            if not _is_finite_num(val):
                valid = False
                break
            sign = -1.0 if obj.get("direction", "max") == "min" else 1.0
            vec.append(sign * float(val))
        if valid:
            eligible.append((cand_id, tuple(vec)))
    frontier: list[str] = []
    for cid, vec in eligible:
        dominated = False
        for other_id, other_vec in eligible:
            if other_id == cid:
                continue
            if all(o >= v for o, v in zip(other_vec, vec, strict=True)) and any(
                o > v for o, v in zip(other_vec, vec, strict=True)
            ):
                dominated = True
                break
        if not dominated:
            frontier.append(cid)
    return sorted(frontier)


def build_strategy_candidate(
    *,
    attempt_id: str,
    eval_contract_id: str | None = None,
    endpoint: str | None = None,
    direction: str = "max",
    measurement_validity: str = "NOT_MEASURED",
    metrics: Mapping[str, object] | None = None,
    control_metrics: Mapping[str, object] | None = None,
    metric_value: object = None,
    metric_delta: object = None,
    verdict: str = "PENDING",
    implementation_assessment: str = "NOT_CHECKED",
    state: str = "",
    role: str = "",
    gpu_hours: float = 0.0,
) -> dict[str, object]:
    """Build one canonical candidate context shared identically by auto_unpark and lineage."""
    metrics_dict = dict(metrics or {})
    resolved_value: int | float | None = metric_value if _is_finite_num(metric_value) else None
    if resolved_value is None and endpoint:
        raw_val = metrics_dict.get(endpoint)
        if _is_finite_num(raw_val):
            resolved_value = raw_val
    resolved_delta: int | float | None = metric_delta if _is_finite_num(metric_delta) else None
    if resolved_delta is None and endpoint and resolved_value is not None and isinstance(control_metrics, Mapping):
        ctrl_val = control_metrics.get(endpoint)
        if _is_finite_num(ctrl_val):
            try:
                raw_diff = resolved_value - ctrl_val
            except OverflowError:
                raw_diff = None
            if raw_diff is not None and _is_finite_num(raw_diff):
                resolved_delta = -raw_diff if direction == "min" else raw_diff
    is_valid = measurement_validity in {"VALID_OBSERVED", "VALID_PROTECTED"}
    ctx: dict[str, object] = {
        "id": attempt_id,
        "eval_contract_id": eval_contract_id,
        "measurement_validity": measurement_validity,
        "is_valid": is_valid,
        "valid": is_valid,
        "metrics": metrics_dict,
        "metric_value": resolved_value,
        "value": resolved_value,
        "metric_delta": resolved_delta,
        "delta": resolved_delta,
        "verdict": verdict,
        "scientific_assessment": verdict,
        "implementation_assessment": implementation_assessment,
        "impl": implementation_assessment,
        "state": state,
        "role": role,
        "gpu_hours": gpu_hours,
    }
    for key, val in metrics_dict.items():
        if isinstance(key, str) and key not in ctx and _safe_strategy_value(val):
            ctx[key] = val
    return ctx


def evaluate_strategy(
    strategy: Mapping[str, object],
    candidates: Sequence[Mapping[str, object]],
    *,
    clean_wins_count: int = 0,
    fanout: int = 0,
) -> dict[str, object]:
    """Deterministically evaluate tiers, transitions, promote/kill/stack predicates, and Pareto frontiers."""
    mode = str(strategy.get("mode", "freehand"))
    execution_mode = str(strategy.get("execution_mode", "advisory"))
    tiers = strategy.get("tiers") or ()
    promoted: list[str] = []
    killed: list[str] = []
    tier_results: dict[str, dict[str, list[str]]] = {}
    recommendations: list[dict[str, object]] = []
    matched_transitions: list[dict[str, object]] = []

    top_promote = compile_strategy_predicate(str(strategy["promote_if"])) if strategy.get("promote_if") else None
    top_kill = compile_strategy_predicate(str(strategy["kill_if"])) if strategy.get("kill_if") else None
    top_stack = compile_strategy_predicate(str(strategy["stack_if"])) if strategy.get("stack_if") else None

    tier_by_contract: dict[str, Mapping[str, object]] = {}
    for tier in tiers:
        if isinstance(tier, Mapping):
            tier_id = str(tier["id"])
            tier_results[tier_id] = {"promoted": [], "killed": [], "evaluated": []}
            if tier.get("contract_id"):
                tier_by_contract[str(tier["contract_id"])] = tier

    sorted_candidates = sorted(candidates, key=lambda item: str(item.get("id", "")))
    for row in sorted_candidates:
        cid = str(row.get("id", ""))
        if not cid:
            continue
        contract_id = str(row.get("eval_contract_id") or "")
        tier = tier_by_contract.get(contract_id)
        if tier is not None:
            tid = str(tier["id"])
            tier_results[tid]["evaluated"].append(cid)
            t_promote = compile_strategy_predicate(str(tier["promote_if"])) if tier.get("promote_if") else top_promote
            t_kill = compile_strategy_predicate(str(tier["kill_if"])) if tier.get("kill_if") else top_kill
            if t_kill is not None and t_kill(row):
                killed.append(cid)
                tier_results[tid]["killed"].append(cid)
                recommendations.append({
                    "attempt_id": cid, "action": "kill", "tier": tid,
                    "reason": f"Matched kill_if predicate in tier {tid}",
                })
            elif t_promote is not None and t_promote(row):
                promoted.append(cid)
                tier_results[tid]["promoted"].append(cid)
                rec: dict[str, object] = {
                    "attempt_id": cid, "action": "promote", "tier": tid,
                    "reason": f"Matched promote_if predicate in tier {tid}",
                }
                if tier.get("next_tier"):
                    rec["next_tier"] = str(tier["next_tier"])
                recommendations.append(rec)
        else:
            if top_kill is not None and top_kill(row):
                killed.append(cid)
                recommendations.append({
                    "attempt_id": cid, "action": "kill", "reason": "Matched strategy kill_if predicate",
                })
            elif top_promote is not None and top_promote(row):
                promoted.append(cid)
                recommendations.append({
                    "attempt_id": cid, "action": "promote", "reason": "Matched strategy promote_if predicate",
                })

    objectives = strategy.get("pareto_objectives")
    frontier = _pareto_frontier(candidates, objectives) if isinstance(objectives, (list, tuple)) and objectives else []

    threshold = int(strategy.get("min_clean_wins_to_stack", 2))
    study_ctx = {
        "clean_wins": clean_wins_count,
        "promoted_count": len(promoted),
        "killed_count": len(killed),
        "fanout": fanout,
        "frontier_count": len(frontier),
        "min_clean_wins_to_stack": threshold,
    }
    for edge in strategy.get("transitions") or ():
        if not isinstance(edge, Mapping):
            continue
        src = str(edge.get("from_tier") or edge.get("from") or "")
        dst = str(edge.get("to_tier") or edge.get("to") or "")
        edge_action = str(edge.get("action") or "transition")
        if not src or not dst:
            continue
        when_pred = compile_strategy_predicate(str(edge["when"])) if edge.get("when") is not None else None
        if src == "study":
            if when_pred is None or when_pred(study_ctx):
                matched_transitions.append({"from_tier": src, "to_tier": dst, "action": edge_action, "scope": "study"})
                recommendations.append({
                    "action": edge_action, "from_tier": src, "to_tier": dst,
                    "reason": f"Matched study transition {src} -> {dst}",
                })
            continue
        for row in sorted_candidates:
            cid = str(row.get("id", ""))
            if not cid:
                continue
            contract_id = str(row.get("eval_contract_id") or "")
            tier = tier_by_contract.get(contract_id)
            row_tier = str(tier["id"]) if tier is not None else ""
            if src not in {"*", row_tier, contract_id}:
                continue
            if when_pred is None or when_pred(row):
                matched_transitions.append({
                    "attempt_id": cid, "from_tier": src, "to_tier": dst, "action": edge_action,
                })
                recommendations.append({
                    "attempt_id": cid, "action": edge_action, "from_tier": src, "to_tier": dst,
                    "reason": f"Matched transition {src} -> {dst}",
                })

    if top_stack is not None:
        ready_for_stack = bool(top_stack(study_ctx))
    elif mode in {"freehand", "pareto", "successive_halving"} or tiers:
        ready_for_stack = False
    else:
        ready_for_stack = clean_wins_count >= threshold

    return {
        "mode": mode,
        "execution_mode": execution_mode,
        "promoted": sorted(dict.fromkeys(promoted)),
        "killed": sorted(dict.fromkeys(killed)),
        "pareto_frontier": frontier,
        "tiers": tier_results,
        "transitions": matched_transitions,
        "ready_for_stack": ready_for_stack,
        "recommendations": recommendations,
    }


# ---------------------------------------------------------------------------
# Reporting freshness policy, obligation coalescing, and debt projection
# ---------------------------------------------------------------------------

REPORT_PUBLICATION_KIND = "report_publication"
REPORT_PUBLICATION_SCHEMA_ID = "looplab.report-publication/v1"
DEFAULT_MAX_SILENCE_HOURS = 3.0

_ACTIVE_OBLIGATION_STATES = frozenset({
    d.ObligationState.PENDING,
    d.ObligationState.CLAIMED,
    d.ObligationState.RUNNING,
    d.ObligationState.RETRY_WAIT,
    d.ObligationState.NEEDS_BACKFILL,
    "PENDING",
    "OPEN",
    "CLAIMED",
    "RUNNING",
    "RETRY_WAIT",
    "NEEDS_BACKFILL",
})
_RUNNING_ATTEMPT_STATES = frozenset({
    d.AttemptState.RUNNING,
    d.AttemptState.STARTING,
    "RUNNING",
    "STARTING",
})
_RUNNING_STAGE_STATES = frozenset({
    d.StageState.RUNNING,
    d.StageState.STARTING,
    d.StageState.GRANTED,
    "RUNNING",
    "STARTING",
    "GRANTED",
})
_PRIORITY_RANK: dict[str, int] = {
    d.PriorityClass.INFO.value: 0,
    d.PriorityClass.SHOULD.value: 1,
    d.PriorityClass.MUST.value: 2,
}
_REASON_RANK: dict[str, int] = {
    "manual": 0,
    "attempt_admitted": 1,
    "report_stale": 2,
    "attempt_settled": 3,
}
_MAX_ATTEMPT_EVENTS = 50


@dataclass(frozen=True, slots=True)
class ReportingPolicy:
    """Normalized, domain-agnostic reporting freshness and obligation policy."""

    auto_obligations: bool = False
    on_admit: bool = True
    on_settle: bool = True
    max_silence_hours: float | None = None
    target_ref: str | None = None
    connector_id: str = "external"
    validator_cmd: tuple[str, ...] = ()
    validator_script: str | None = None
    renderer_script: str | None = None
    require_validator_pass: bool = True
    priority_on_admit: d.PriorityClass = d.PriorityClass.SHOULD
    priority_on_settle: d.PriorityClass = d.PriorityClass.MUST
    priority_on_stale: d.PriorityClass = d.PriorityClass.MUST
    stale_severity: str = "warning"
    review_every_settled_attempts: int | None = None


def _utc_iso(value: datetime | None = None) -> str:
    stamp = (value or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return stamp.isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw_val: object) -> datetime | None:
    if isinstance(raw_val, datetime):
        return raw_val.astimezone(timezone.utc) if raw_val.tzinfo is not None else raw_val.replace(tzinfo=timezone.utc)
    if not isinstance(raw_val, str) or not raw_val.strip():
        return None
    text = raw_val.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    with suppress(ValueError):
        dt = datetime.fromisoformat(text)
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return None


def _finite_pos_float(value: object) -> float | None:
    if type(value) in (int, float) and isfinite(float(value)) and float(value) > 0.0:
        return float(value)
    return None


def _parse_priority(raw: object, default: d.PriorityClass) -> d.PriorityClass:
    if isinstance(raw, d.PriorityClass):
        return raw
    if isinstance(raw, str):
        norm = raw.strip().lower()
        with suppress(ValueError):
            return d.PriorityClass(norm)
    return default


def _parse_cmd(raw: object) -> tuple[str, ...]:
    if isinstance(raw, (list, tuple)):
        return tuple(str(tok) for tok in raw if isinstance(tok, (str, int, float)) and str(tok).strip())
    if isinstance(raw, str) and raw.strip():
        with suppress(ValueError):
            return tuple(shlex.split(raw.strip()))
    return ()


def _merge_reporting_dict(
    reporting_config: Mapping[str, object] | None,
    revision: d.ProtocolRevision | Mapping[str, object] | None = None,
) -> dict[str, object]:
    merged: dict[str, object] = {}
    if isinstance(reporting_config, Mapping):
        merged.update(reporting_config)
        for nested_key in ("obligations", "freshness", "policy"):
            nested = reporting_config.get(nested_key)
            if isinstance(nested, Mapping):
                for k, v in nested.items():
                    merged.setdefault(k, v)
                if nested_key == "obligations" and "enabled" in nested and "auto_obligations" not in merged:
                    merged["auto_obligations"] = nested["enabled"]
    strategy: Mapping[str, object] | None = None
    if isinstance(revision, d.ProtocolRevision):
        strategy = revision.experiment_strategy
    elif isinstance(revision, Mapping):
        raw_strat = revision.get("experiment_strategy")
        if isinstance(raw_strat, Mapping):
            strategy = raw_strat
    if isinstance(strategy, Mapping):
        study_policy = strategy.get("reporting_policy")
        if isinstance(study_policy, Mapping):
            merged.update(study_policy)
            if "enabled" in study_policy and "auto_obligations" not in study_policy:
                merged["auto_obligations"] = study_policy["enabled"]
    return merged


def _resolve_target_ref(merged: Mapping[str, object]) -> str | None:
    raw_ref = merged.get("target_ref")
    if isinstance(raw_ref, str) and raw_ref.strip():
        return raw_ref.strip()
    raw_target = merged.get("target")
    if isinstance(raw_target, str) and raw_target.strip():
        return raw_target.strip()
    if isinstance(raw_target, Mapping):
        for key in ("ref", "target_ref", "id", "page_id"):
            val = raw_target.get(key)
            if isinstance(val, (str, int)) and str(val).strip():
                return str(val).strip()
    raw_pub = merged.get("publisher")
    if isinstance(raw_pub, Mapping):
        pub_ref = raw_pub.get("target_ref") or raw_pub.get("target")
        if isinstance(pub_ref, str) and pub_ref.strip():
            return pub_ref.strip()
    return None


def _resolve_connector_id(merged: Mapping[str, object], target_ref: str | None) -> str:
    raw_conn = merged.get("connector_id")
    if isinstance(raw_conn, str) and raw_conn.strip():
        return raw_conn.strip()
    raw_pub = merged.get("publisher")
    if isinstance(raw_pub, str) and raw_pub.strip():
        return raw_pub.strip()
    if isinstance(raw_pub, Mapping):
        for key in ("connector_id", "mode", "type"):
            val = raw_pub.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    if target_ref and ":" in target_ref:
        prefix = target_ref.split(":", 1)[0].strip().lower()
        if prefix:
            return prefix
    return "external"


def _resolve_silence_hours(
    mapping: Mapping[str, object],
    *,
    default_if_auto: bool = False,
    fallback: float | None = None,
) -> float | None:
    if "max_silence_hours" in mapping:
        raw_silence = mapping.get("max_silence_hours")
    elif "stale_report_hours" in mapping:
        raw_silence = mapping.get("stale_report_hours")
    else:
        if fallback is not None:
            return fallback
        return DEFAULT_MAX_SILENCE_HOURS if default_if_auto else None
    if raw_silence is False or raw_silence == 0 or raw_silence == 0.0:
        return None
    parsed = _finite_pos_float(raw_silence)
    if parsed is not None:
        return parsed
    if fallback is not None:
        return fallback
    return DEFAULT_MAX_SILENCE_HOURS if default_if_auto else None


def _normalize_target_entries(
    merged: Mapping[str, object],
) -> list[dict[str, object]]:
    """Normalize configured multi-target entries inheriting top-level defaults."""
    raw_targets = merged.get("targets")
    if not isinstance(raw_targets, (list, tuple)) or not raw_targets:
        return []
    auto_obligations = bool(merged.get("auto_obligations") is True)
    base_max_silence = _resolve_silence_hours(merged, default_if_auto=auto_obligations)
    base_validator_cmd = list(_parse_cmd(merged.get("validator_cmd")))
    raw_vscript = merged.get("validator_script")
    base_validator_script = raw_vscript.strip() if isinstance(raw_vscript, str) and raw_vscript.strip() else None
    raw_rscript = merged.get("renderer_script")
    base_renderer_script = raw_rscript.strip() if isinstance(raw_rscript, str) and raw_rscript.strip() else None
    base_require_val = merged.get("require_validator_pass") is not False
    raw_sev = str(merged.get("stale_severity") or "warning").strip().lower()
    base_stale_sev = raw_sev if raw_sev in {"warning", "error"} else "warning"

    normalized: list[dict[str, object]] = []
    for idx, item in enumerate(raw_targets):
        if not isinstance(item, Mapping):
            continue
        tref = str(item.get("target_ref") or "").strip()
        if not tref:
            continue
        tid = str(item.get("id") or tref or f"target-{idx + 1}").strip()
        raw_conn = item.get("connector_id")
        if isinstance(raw_conn, str) and raw_conn.strip():
            t_conn = raw_conn.strip()
        elif ":" in tref and tref.split(":", 1)[0].strip():
            t_conn = tref.split(":", 1)[0].strip().lower()
        else:
            t_conn = _resolve_connector_id(merged, tref)
        t_auto_obs = (
            bool(item["auto_obligations"])
            if "auto_obligations" in item and item.get("auto_obligations") is not None
            else auto_obligations
        )
        t_max_silence = _resolve_silence_hours(
            item,
            default_if_auto=False,
            fallback=(base_max_silence if t_auto_obs else None),
        )
        t_val_cmd = (
            list(_parse_cmd(item.get("validator_cmd")))
            if "validator_cmd" in item and item.get("validator_cmd") is not None
            else list(base_validator_cmd)
        )
        if "validator_script" in item:
            rv = item.get("validator_script")
            t_vscript = rv.strip() if isinstance(rv, str) and rv.strip() else None
        else:
            t_vscript = base_validator_script
        if "renderer_script" in item:
            rr = item.get("renderer_script")
            t_rscript = rr.strip() if isinstance(rr, str) and rr.strip() else None
        else:
            t_rscript = base_renderer_script
        t_req_val = (
            item["require_validator_pass"] is not False
            if "require_validator_pass" in item and item.get("require_validator_pass") is not None
            else base_require_val
        )
        raw_tsev = str(item.get("stale_severity") or "").strip().lower()
        t_stale_sev = raw_tsev if raw_tsev in {"warning", "error"} else base_stale_sev
        raw_study_globs = item.get("match_study_globs")
        raw_arm_globs = item.get("match_arm_globs")
        raw_tags = item.get("match_tags")
        normalized.append({
            "id": tid,
            "target_ref": tref,
            "connector_id": t_conn,
            "auto_obligations": t_auto_obs,
            "max_silence_hours": t_max_silence,
            "validator_cmd": t_val_cmd,
            "validator_script": t_vscript,
            "renderer_script": t_rscript,
            "require_validator_pass": t_req_val,
            "stale_severity": t_stale_sev,
            "default": bool(item.get("default") is True),
            "match_study_globs": _dedupe_str_list(raw_study_globs if isinstance(raw_study_globs, (list, tuple)) else ()),
            "match_arm_globs": _dedupe_str_list(raw_arm_globs if isinstance(raw_arm_globs, (list, tuple)) else ()),
            "match_tags": _dedupe_str_list(raw_tags if isinstance(raw_tags, (list, tuple)) else ()),
        })
    return normalized


def find_configured_target(
    reporting_cfg: Mapping[str, object] | None,
    target_ref: str | None,
) -> dict[str, object] | None:
    """Return normalized target spec matching target_ref from reporting_cfg['targets'], if configured."""
    if not target_ref or not isinstance(target_ref, str) or not target_ref.strip():
        return None
    want = target_ref.strip()
    merged = _merge_reporting_dict(reporting_cfg)
    for item in _normalize_target_entries(merged):
        if item.get("target_ref") == want:
            return dict(item)
    return None


def resolve_report_targets(
    reporting_cfg: Mapping[str, object] | None,
    study_id: str | None = None,
    arm_name: str | None = None,
    tags: Sequence[str] = (),
) -> list[dict[str, object]]:
    """Deterministically route (study_id, arm_name, tags) to 1..N configured reporting targets.

    - If `targets` is not configured, returns a single legacy target derived from top-level `target_ref`.
    - If `targets` is configured, returns all targets where at least one matcher
      (`match_study_globs`, `match_arm_globs`, `match_tags`) matches; if none match,
      falls back to targets with `default: true` (or the first configured target).
    """
    merged = _merge_reporting_dict(reporting_cfg)
    normalized = _normalize_target_entries(merged)
    if not normalized:
        auto_obligations = bool(merged.get("auto_obligations") is True)
        legacy_ref = _resolve_target_ref(merged)
        legacy_conn = _resolve_connector_id(merged, legacy_ref)
        raw_vscript = merged.get("validator_script")
        raw_rscript = merged.get("renderer_script")
        raw_sev = str(merged.get("stale_severity") or "warning").strip().lower()
        return [{
            "id": "default",
            "target_ref": legacy_ref,
            "connector_id": legacy_conn,
            "max_silence_hours": _resolve_silence_hours(merged, default_if_auto=auto_obligations),
            "validator_cmd": list(_parse_cmd(merged.get("validator_cmd"))),
            "validator_script": raw_vscript.strip() if isinstance(raw_vscript, str) and raw_vscript.strip() else None,
            "renderer_script": raw_rscript.strip() if isinstance(raw_rscript, str) and raw_rscript.strip() else None,
            "require_validator_pass": merged.get("require_validator_pass") is not False,
            "stale_severity": raw_sev if raw_sev in {"warning", "error"} else "warning",
            "default": True,
            "match_study_globs": [],
            "match_arm_globs": [],
            "match_tags": [],
            "matched_by": ["legacy"],
        }]

    study_norm = study_id.strip().lower() if isinstance(study_id, str) and study_id.strip() else ""
    arm_norm = arm_name.strip().lower() if isinstance(arm_name, str) and arm_name.strip() else ""
    tags_norm = {
        t.strip().lower()
        for t in (tags or ())
        if isinstance(t, str) and t.strip()
    }

    matched: list[dict[str, object]] = []
    seen_refs: set[str] = set()
    for entry in normalized:
        reasons: list[str] = []
        if study_norm:
            for pat in entry["match_study_globs"]:
                if fnmatchcase(study_norm, str(pat).lower()):
                    reasons.append(f"study_glob:{pat}")
        if arm_norm:
            for pat in entry["match_arm_globs"]:
                if fnmatchcase(arm_norm, str(pat).lower()):
                    reasons.append(f"arm_glob:{pat}")
        if tags_norm:
            for tag in entry["match_tags"]:
                if str(tag).lower() in tags_norm:
                    reasons.append(f"tag:{tag}")
        if reasons:
            ref_key = str(entry["target_ref"])
            if ref_key not in seen_refs:
                seen_refs.add(ref_key)
                matched.append({**entry, "matched_by": reasons})

    if matched:
        return matched

    defaults: list[dict[str, object]] = []
    for entry in normalized:
        if entry.get("default") is True:
            ref_key = str(entry["target_ref"])
            if ref_key not in seen_refs:
                seen_refs.add(ref_key)
                defaults.append({**entry, "matched_by": ["default"]})
    if defaults:
        return defaults
    return [{**normalized[0], "matched_by": ["fallback_first"]}]


def policy_for_target(
    base_policy: ReportingPolicy,
    target_spec: Mapping[str, object] | None,
) -> ReportingPolicy:
    """Return a ReportingPolicy specialized with a resolved target's overrides."""
    if not isinstance(target_spec, Mapping):
        return base_policy
    raw_ref = target_spec.get("target_ref")
    target_ref = raw_ref.strip() if isinstance(raw_ref, str) and raw_ref.strip() else base_policy.target_ref
    raw_conn = target_spec.get("connector_id")
    connector_id = raw_conn.strip() if isinstance(raw_conn, str) and raw_conn.strip() else base_policy.connector_id
    auto_obs = (
        bool(target_spec["auto_obligations"])
        if "auto_obligations" in target_spec and target_spec.get("auto_obligations") is not None
        else base_policy.auto_obligations
    )
    if "max_silence_hours" in target_spec:
        raw_ms = target_spec.get("max_silence_hours")
        max_silence = _finite_pos_float(raw_ms) if raw_ms is not None else None
    else:
        max_silence = base_policy.max_silence_hours if auto_obs else None
    raw_vcmd = target_spec.get("validator_cmd")
    validator_cmd = _parse_cmd(raw_vcmd) if raw_vcmd is not None else base_policy.validator_cmd
    if "validator_script" in target_spec:
        rv = target_spec.get("validator_script")
        validator_script = rv.strip() if isinstance(rv, str) and rv.strip() else None
    else:
        validator_script = base_policy.validator_script
    if "renderer_script" in target_spec:
        rr = target_spec.get("renderer_script")
        renderer_script = rr.strip() if isinstance(rr, str) and rr.strip() else None
    else:
        renderer_script = base_policy.renderer_script
    req_val = (
        target_spec["require_validator_pass"] is not False
        if "require_validator_pass" in target_spec and target_spec.get("require_validator_pass") is not None
        else base_policy.require_validator_pass
    )
    raw_sev = str(target_spec.get("stale_severity") or "").strip().lower()
    stale_sev = raw_sev if raw_sev in {"warning", "error"} else base_policy.stale_severity
    return replace(
        base_policy,
        auto_obligations=auto_obs,
        target_ref=target_ref,
        connector_id=connector_id,
        max_silence_hours=max_silence,
        validator_cmd=validator_cmd,
        validator_script=validator_script,
        renderer_script=renderer_script,
        require_validator_pass=req_val,
        stale_severity=stale_sev,
    )


def extract_attempt_report_tags(
    *,
    attempt: d.Attempt | Mapping[str, object] | None = None,
    experiment: d.Experiment | Mapping[str, object] | None = None,
    merged_cfg: Mapping[str, object] | None = None,
    extra_context: Mapping[str, object] | None = None,
) -> tuple[str, ...]:
    """Collect normalized reporting routing tags from attempt plan, experiment metadata, and config."""
    collected: list[str] = []

    def _add(raw: object) -> None:
        if isinstance(raw, str) and raw.strip():
            collected.append(raw.strip())
        elif isinstance(raw, (list, tuple, set)):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    collected.append(item.strip())

    if isinstance(merged_cfg, Mapping):
        _add(merged_cfg.get("tags"))
    if isinstance(attempt, d.Attempt):
        _add(attempt.plan.get("tags"))
        _add(attempt.plan.get("report_tags"))
    elif isinstance(attempt, Mapping):
        plan = attempt.get("plan")
        if isinstance(plan, Mapping):
            _add(plan.get("tags"))
            _add(plan.get("report_tags"))
        _add(attempt.get("tags"))
    if isinstance(experiment, d.Experiment):
        if experiment.wave_id:
            _add(experiment.wave_id)
    elif isinstance(experiment, Mapping):
        if experiment.get("wave_id"):
            _add(experiment.get("wave_id"))
        _add(experiment.get("tags"))
    if isinstance(extra_context, Mapping):
        _add(extra_context.get("tags"))
        _add(extra_context.get("report_tags"))
    return tuple(_dedupe_str_list(collected))


def resolve_reporting_policy(
    reporting_config: Mapping[str, object] | None,
    revision: d.ProtocolRevision | Mapping[str, object] | None = None,
) -> ReportingPolicy:
    """Resolve effective universal reporting obligation & freshness policy for a study."""
    merged = _merge_reporting_dict(reporting_config, revision)
    auto_obligations = bool(merged.get("auto_obligations") is True)
    raw_on_admit = merged.get("on_admit")
    if raw_on_admit is None:
        raw_on_admit = merged.get("trigger_on_admitted")
    raw_on_settle = merged.get("on_settle")
    if raw_on_settle is None:
        raw_on_settle = merged.get("trigger_on_settled")
    on_admit = raw_on_admit is not False
    on_settle = raw_on_settle is not False

    raw_rev_cadence = merged.get("review_every_settled_attempts")
    if raw_rev_cadence is None:
        raw_rev_cadence = merged.get("redteam_every_settled_attempts")
    review_every_settled_attempts = (
        int(raw_rev_cadence)
        if type(raw_rev_cadence) is int and raw_rev_cadence > 0
        else None
    )

    max_silence_hours = _resolve_silence_hours(merged, default_if_auto=auto_obligations)

    target_ref = _resolve_target_ref(merged)
    if target_ref is None:
        norm_targets = _normalize_target_entries(merged)
        if norm_targets:
            def_t = next((t for t in norm_targets if t.get("default") is True), norm_targets[0])
            target_ref = str(def_t.get("target_ref") or "") or None
    connector_id = _resolve_connector_id(merged, target_ref)
    validator_cmd = _parse_cmd(merged.get("validator_cmd"))
    raw_vscript = merged.get("validator_script")
    validator_script = raw_vscript.strip() if isinstance(raw_vscript, str) and raw_vscript.strip() else None
    raw_rscript = merged.get("renderer_script")
    renderer_script = raw_rscript.strip() if isinstance(raw_rscript, str) and raw_rscript.strip() else None
    require_validator_pass = merged.get("require_validator_pass") is not False
    prio_admit = _parse_priority(merged.get("priority_on_admit"), d.PriorityClass.SHOULD)
    prio_settle = _parse_priority(merged.get("priority_on_settle"), d.PriorityClass.MUST)
    prio_stale = _parse_priority(merged.get("priority_on_stale"), d.PriorityClass.MUST)
    raw_sev = str(merged.get("stale_severity") or "warning").strip().lower()
    stale_severity = raw_sev if raw_sev in {"warning", "error"} else "warning"

    return ReportingPolicy(
        auto_obligations=auto_obligations,
        on_admit=on_admit,
        on_settle=on_settle,
        max_silence_hours=max_silence_hours,
        target_ref=target_ref,
        connector_id=connector_id,
        validator_cmd=validator_cmd,
        validator_script=validator_script,
        renderer_script=renderer_script,
        require_validator_pass=require_validator_pass,
        priority_on_admit=prio_admit,
        priority_on_settle=prio_settle,
        priority_on_stale=prio_stale,
        stale_severity=stale_severity,
        review_every_settled_attempts=review_every_settled_attempts,
    )


def _max_priority(first: d.PriorityClass, second: d.PriorityClass) -> d.PriorityClass:
    return first if _PRIORITY_RANK[first.value] >= _PRIORITY_RANK[second.value] else second


def _coalesce_key(study_id: str, target_ref: str | None = None) -> str:
    if isinstance(target_ref, str) and target_ref.strip():
        return f"{REPORT_PUBLICATION_KIND}:{study_id}:{target_ref.strip()}"
    return f"{REPORT_PUBLICATION_KIND}:{study_id}"


def _dedupe_str_list(items: Sequence[object]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            tok = item.strip()
            if tok and tok not in seen:
                seen.add(tok)
                result.append(tok)
    return result


def _build_description(
    study_id: str,
    *,
    admitted: Sequence[str],
    settled: Sequence[str],
    target_ref: str | None,
    report_stale: bool,
    report_age_hours: float | None,
) -> str:
    parts: list[str] = [f"Study {study_id!r} report update required"]
    counts: list[str] = []
    if admitted:
        counts.append(f"{len(admitted)} admitted ({', '.join(admitted[:4])})")
    if settled:
        counts.append(f"{len(settled)} settled ({', '.join(settled[:4])})")
    if counts:
        parts.append("; ".join(counts))
    if report_stale:
        age_txt = f"{report_age_hours:.2f}h" if report_age_hours is not None else "overdue"
        parts.append(f"REPORT_STALE ({age_txt})")
    if target_ref:
        parts.append(f"target={target_ref}")
    return " | ".join(parts)


def upsert_report_publication_obligation(
    snapshot: d.AuthoritySnapshot,
    study: d.Study,
    policy: ReportingPolicy,
    *,
    reason: str,
    now_utc: datetime,
    attempt: d.Attempt | None = None,
    experiment: d.Experiment | None = None,
    report_age_hours: float | None = None,
    extra_context: Mapping[str, object] | None = None,
) -> tuple[d.Obligation, bool]:
    """Create or coalesce the open report_publication obligation for (study_id, target_ref)."""
    extra_target = extra_context.get("target_ref") if isinstance(extra_context, Mapping) else None
    requested_target = (
        extra_target.strip()
        if isinstance(extra_target, str) and extra_target.strip()
        else (policy.target_ref.strip() if isinstance(policy.target_ref, str) and policy.target_ref.strip() else None)
    )
    key_str = _coalesce_key(study.study_id, requested_target)
    legacy_key_str = _coalesce_key(study.study_id, None)
    now_iso = _utc_iso(now_utc)
    existing: d.Obligation | None = None
    study_report_obs = [
        row for row in snapshot.obligations
        if row.study_id == study.study_id and row.kind == REPORT_PUBLICATION_KIND
    ]
    active_obs = [row for row in study_report_obs if row.state in _ACTIVE_OBLIGATION_STATES]
    for row in active_obs:
        if row.coalesce_key == key_str:
            existing = row
            break
    if existing is None:
        for row in active_obs:
            row_tref_raw = row.envelope.context.get("target_ref")
            row_tref = row_tref_raw.strip() if isinstance(row_tref_raw, str) and row_tref_raw.strip() else None
            if requested_target is not None:
                if row_tref == requested_target or (row.coalesce_key == legacy_key_str and row_tref is None):
                    existing = row
                    break
            elif row_tref is None and row.coalesce_key == legacy_key_str:
                existing = row
                break

    if reason == "attempt_settled":
        desired_priority = policy.priority_on_settle
    elif reason == "report_stale":
        desired_priority = policy.priority_on_stale
    elif reason == "attempt_admitted":
        desired_priority = policy.priority_on_admit
    else:
        desired_priority = d.PriorityClass.SHOULD

    old_ctx: Mapping[str, object] = existing.envelope.context if existing is not None else {}
    raw_pending = old_ctx.get("pending_attempt_ids")
    raw_admitted = old_ctx.get("admitted_attempt_ids")
    raw_settled = old_ctx.get("settled_attempt_ids")
    raw_reasons = old_ctx.get("reasons")
    pending_ids = _dedupe_str_list(raw_pending if isinstance(raw_pending, (list, tuple)) else ())
    admitted_ids = _dedupe_str_list(raw_admitted if isinstance(raw_admitted, (list, tuple)) else ())
    settled_ids = _dedupe_str_list(raw_settled if isinstance(raw_settled, (list, tuple)) else ())
    reasons = _dedupe_str_list(raw_reasons if isinstance(raw_reasons, (list, tuple)) else ())
    if reason and reason not in reasons:
        reasons.append(reason)

    raw_events = old_ctx.get("attempt_events")
    attempt_events: list[dict[str, object]] = [
        dict(item) for item in (raw_events if isinstance(raw_events, (list, tuple)) else ())
        if isinstance(item, Mapping)
    ]

    if attempt is not None:
        aid = attempt.attempt_id
        if aid not in pending_ids:
            pending_ids.append(aid)
        if reason == "attempt_admitted" and aid not in admitted_ids:
            admitted_ids.append(aid)
        if reason == "attempt_settled" and aid not in settled_ids:
            settled_ids.append(aid)
        ev_entry: dict[str, object] = {
            "attempt_id": aid,
            "experiment_id": attempt.experiment_id,
            "arm_name": experiment.arm_name if experiment is not None else aid,
            "event": reason,
            "state": attempt.state.value,
            "measurement_validity": attempt.measurement_validity.value,
            "at_utc": now_iso,
        }
        attempt_events.append(ev_entry)
        if len(attempt_events) > _MAX_ATTEMPT_EVENTS:
            attempt_events = attempt_events[-_MAX_ATTEMPT_EVENTS:]

    if isinstance(extra_context, Mapping):
        for raw_list_key, target_list in (
            ("pending_attempt_ids", pending_ids),
            ("admitted_attempt_ids", admitted_ids),
            ("settled_attempt_ids", settled_ids),
        ):
            extra_vals = extra_context.get(raw_list_key)
            if isinstance(extra_vals, (list, tuple)):
                for item in extra_vals:
                    if isinstance(item, str) and item.strip() and item.strip() not in target_list:
                        target_list.append(item.strip())
                        if item.strip() not in pending_ids:
                            pending_ids.append(item.strip())

    old_reason = str(old_ctx.get("reason") or "")
    effective_reason = (
        reason
        if _REASON_RANK.get(reason, 0) >= _REASON_RANK.get(old_reason, 0)
        else old_reason
    ) or reason

    target_ref = requested_target or (
        str(old_ctx["target_ref"]).strip()
        if isinstance(old_ctx.get("target_ref"), str) and old_ctx["target_ref"].strip()
        else None
    )
    extra_tid = extra_context.get("target_id") if isinstance(extra_context, Mapping) else None
    target_id = (
        extra_tid.strip()
        if isinstance(extra_tid, str) and extra_tid.strip()
        else (
            str(old_ctx["target_id"]).strip()
            if isinstance(old_ctx.get("target_id"), str) and old_ctx["target_id"].strip()
            else None
        )
    )
    eff_coalesce_key = _coalesce_key(study.study_id, target_ref)

    report_stale = bool(old_ctx.get("report_stale")) or reason == "report_stale"
    eff_age = (
        round(float(report_age_hours), 2)
        if report_age_hours is not None and isfinite(float(report_age_hours))
        else old_ctx.get("report_age_hours")
    )

    if existing is not None:
        cycle_no = int(old_ctx.get("cycle", 1) or 1)
        ob_id = existing.obligation_id
        priority = _max_priority(existing.priority_class, desired_priority)
        opened_at = str(old_ctx.get("opened_at_utc") or now_iso)
    else:
        existing_ids = {row.obligation_id for row in study_report_obs}
        same_target_hist = [
            row for row in study_report_obs
            if (
                str(row.envelope.context.get("target_ref")).strip()
                if isinstance(row.envelope.context.get("target_ref"), str)
                and row.envelope.context.get("target_ref").strip()
                else None
            ) == target_ref
        ]
        cycle_no = len(same_target_hist) + 1
        while True:
            digest_in = (study.study_id, target_ref, cycle_no) if target_ref else (study.study_id, cycle_no)
            ob_id = f"report-pub:{d.content_digest(digest_in)[:16]}"
            if ob_id not in existing_ids:
                break
            cycle_no += 1
        priority = desired_priority
        opened_at = now_iso

    ctx: dict[str, object] = {
        "study_id": study.study_id,
        "cycle": cycle_no,
        "reason": effective_reason,
        "reasons": reasons,
        "pending_attempt_ids": pending_ids,
        "admitted_attempt_ids": admitted_ids,
        "settled_attempt_ids": settled_ids,
        "attempt_events": attempt_events,
        "target_ref": target_ref,
        "target_id": target_id,
        "connector_id": policy.connector_id,
        "validator_cmd": list(policy.validator_cmd) if policy.validator_cmd else None,
        "validator_script": policy.validator_script,
        "renderer_script": policy.renderer_script,
        "max_silence_hours": policy.max_silence_hours,
        "require_validator_pass": policy.require_validator_pass,
        "report_stale": report_stale,
        "report_age_hours": eff_age,
        "opened_at_utc": opened_at,
        "updated_at_utc": now_iso,
        "description": _build_description(
            study.study_id,
            admitted=admitted_ids,
            settled=settled_ids,
            target_ref=target_ref,
            report_stale=report_stale,
            report_age_hours=float(eff_age) if type(eff_age) in (int, float) else None,
        ),
    }
    input_digest = d.content_digest({
        "study_id": study.study_id,
        "target_ref": target_ref,
        "cycle": cycle_no,
        "pending_attempt_ids": pending_ids,
        "admitted_attempt_ids": admitted_ids,
        "settled_attempt_ids": settled_ids,
        "reasons": reasons,
        "report_stale": report_stale,
    })
    envelope = d.TaskEnvelope(
        ob_id,
        input_digest,
        study.protocol_rev,
        REPORT_PUBLICATION_SCHEMA_ID,
        ctx,
    )
    if existing is not None:
        updated = replace(
            existing,
            envelope=envelope,
            priority_class=priority,
            coalesce_key=eff_coalesce_key,
        )
        return updated, False
    created = d.Obligation(
        obligation_id=ob_id,
        namespace_id=study.namespace_id,
        study_id=study.study_id,
        kind=REPORT_PUBLICATION_KIND,
        envelope=envelope,
        priority_class=priority,
        state=d.ObligationState.PENDING,
        acceptance=d.AcceptanceMode.SCHEMA_READBACK,
        coalesce_key=eff_coalesce_key,
    )
    return created, True


def _as_wire(snapshot: d.AuthoritySnapshot | Mapping[str, object]) -> Mapping[str, object]:
    if isinstance(snapshot, Mapping):
        return snapshot
    wire = d.to_wire(snapshot)
    return wire if isinstance(wire, Mapping) else {}


def extract_publication_records(
    snapshot: d.AuthoritySnapshot | Mapping[str, object],
    *,
    study_id: str | None = None,
    external_publications: Sequence[Mapping[str, object]] = (),
) -> list[dict[str, Any]]:
    """Extract confirmed publication timestamps and metadata from authority obligations and outbox."""
    wire = _as_wire(snapshot)
    records: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str, str]] = set()

    for ob in wire.get("obligations") or ():
        if not isinstance(ob, Mapping):
            continue
        ob_study = str(ob.get("study_id") or "")
        if study_id is not None and ob_study != study_id:
            continue
        kind = str(ob.get("kind") or "")
        state = str(ob.get("state") or "")
        if state != d.ObligationState.SATISFIED.value:
            continue
        rcpt = ob.get("receipt") if isinstance(ob.get("receipt"), Mapping) else {}
        if rcpt.get("accepted") is not True:
            continue
        payload = rcpt.get("payload") if isinstance(rcpt.get("payload"), Mapping) else {}
        env = ob.get("envelope") if isinstance(ob.get("envelope"), Mapping) else {}
        ctx = env.get("context") if isinstance(env.get("context"), Mapping) else {}

        if kind == REPORT_PUBLICATION_KIND:
            if payload.get("validator_passed") is not True:
                continue
            pub_at = _parse_iso_utc(payload.get("published_at_utc") or ctx.get("updated_at_utc"))
            if pub_at is None:
                continue
            target_ref = str(payload.get("target_ref") or ctx.get("target_ref") or "") or None
            version = str(payload.get("version") or "") or None
            evidence_ref = str(payload.get("evidence_ref") or rcpt.get("evidence_ref") or "") or None
            dedupe = (ob_study, target_ref or "", version or "", _utc_iso(pub_at))
            if dedupe in seen_keys:
                continue
            seen_keys.add(dedupe)
            records.append({
                "source": "obligation",
                "obligation_id": str(ob.get("obligation_id") or ""),
                "study_id": ob_study,
                "target_ref": target_ref,
                "version": version,
                "published_at_utc": _utc_iso(pub_at),
                "_dt": pub_at,
                "covered_attempt_ids": list(payload.get("covered_attempt_ids") or ()),
                "validator_passed": True,
                "evidence_ref": evidence_ref,
            })
        elif kind == "publish" and ob.get("delivery_ref"):
            pub_at = _parse_iso_utc(payload.get("published_at_utc") or ctx.get("published_at_utc"))
            if pub_at is None:
                continue
            target_ref = str(ctx.get("target") or "") or None
            version = str(payload.get("version") or "") or None
            dedupe = (ob_study, target_ref or "", version or "", _utc_iso(pub_at))
            if dedupe in seen_keys:
                continue
            seen_keys.add(dedupe)
            records.append({
                "source": "publish_obligation",
                "obligation_id": str(ob.get("obligation_id") or ""),
                "study_id": ob_study,
                "target_ref": target_ref,
                "version": version,
                "published_at_utc": _utc_iso(pub_at),
                "_dt": pub_at,
                "covered_attempt_ids": [],
                "validator_passed": True,
                "evidence_ref": str(ob.get("delivery_ref") or "") or None,
            })

    for item in external_publications:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("status") or "PUBLISHED") != "PUBLISHED":
            continue
        if item.get("validator_passed") is False:
            continue
        pub_study = str(item.get("study_id") or "")
        if study_id is not None and pub_study != study_id:
            continue
        pub_at = _parse_iso_utc(item.get("published_at_utc"))
        if pub_at is None:
            continue
        target_ref = str(item.get("target_ref") or "") or None
        version = str(item.get("version") or "") or None
        dedupe = (pub_study, target_ref or "", version or "", _utc_iso(pub_at))
        if dedupe in seen_keys:
            continue
        seen_keys.add(dedupe)
        records.append({
            "source": "publications_outbox",
            "obligation_id": str(item.get("obligation_id") or "") or None,
            "study_id": pub_study,
            "target_ref": target_ref,
            "version": version,
            "published_at_utc": _utc_iso(pub_at),
            "_dt": pub_at,
            "covered_attempt_ids": list(item.get("covered_attempt_ids") or ()),
            "validator_passed": True,
            "evidence_ref": str(item.get("evidence_ref") or "") or None,
        })

    records.sort(key=lambda r: r["_dt"])
    return records


def _remediation_hint(
    study_id: str,
    target_ref: str | None,
    *,
    has_validator_cmd: bool,
) -> str:
    parts = ["ll report record", "--study", study_id]
    if target_ref:
        parts.extend(["--target-ref", target_ref])
    parts.extend(["--version", "<VER>"])
    if has_validator_cmd:
        parts.append("--run-validator")
    else:
        parts.extend(["--validation-report", "<VALIDATION_JSON>"])
    return " ".join(parts)


def compute_reporting_debt(
    snapshot: d.AuthoritySnapshot | Mapping[str, object],
    *,
    reporting_config: Mapping[str, object] | None = None,
    study_id: str | None = None,
    now_utc: datetime | None = None,
    external_publications: Sequence[Mapping[str, object]] = (),
) -> dict[str, Any]:
    """Compute reporting freshness, pending obligations, and per-target REPORT_STALE status."""
    wire = _as_wire(snapshot)
    ref_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)

    studies_all = [row for row in (wire.get("studies") or ()) if isinstance(row, Mapping) and row.get("study_id")]
    revisions_by_key: dict[tuple[str, int], Mapping[str, object]] = {}
    for rev in wire.get("revisions") or ():
        if isinstance(rev, Mapping) and rev.get("study_id") is not None and rev.get("protocol_rev") is not None:
            revisions_by_key[(str(rev["study_id"]), int(rev["protocol_rev"]))] = rev

    experiments_by_id: dict[str, Mapping[str, object]] = {}
    for exp in wire.get("experiments") or ():
        if isinstance(exp, Mapping) and exp.get("experiment_id"):
            experiments_by_id[str(exp["experiment_id"])] = exp

    obs_by_study: dict[str, list[Mapping[str, object]]] = {}
    for ob in wire.get("obligations") or ():
        if isinstance(ob, Mapping) and str(ob.get("kind") or "") == REPORT_PUBLICATION_KIND:
            sid = str(ob.get("study_id") or "")
            if sid:
                obs_by_study.setdefault(sid, []).append(ob)

    if study_id is not None:
        target_studies = [row for row in studies_all if str(row["study_id"]) == study_id]
    else:
        active_or_indebted_ids = {
            str(s["study_id"]) for s in studies_all
            if str(s.get("state") or "") in {"OPEN", "DRAINING"}
        } | {
            sid for sid, rows in obs_by_study.items()
            if any(str(r.get("state") or "") in _ACTIVE_OBLIGATION_STATES for r in rows)
        }
        if active_or_indebted_ids:
            target_studies = [row for row in studies_all if str(row["study_id"]) in active_or_indebted_ids]
        else:
            target_studies = studies_all[-1:] if studies_all else []

    attempts_by_study: dict[str, list[Mapping[str, object]]] = {}
    for att in wire.get("attempts") or ():
        if isinstance(att, Mapping) and att.get("study_id") and att.get("state") != "SUPERSEDED":
            attempts_by_study.setdefault(str(att["study_id"]), []).append(att)

    stages_by_att: dict[str, list[Mapping[str, object]]] = {}
    for st in wire.get("stages") or ():
        if isinstance(st, Mapping) and st.get("attempt_id"):
            stages_by_att.setdefault(str(st["attempt_id"]), []).append(st)

    existing_server_debt = wire.get("reporting_debt") if isinstance(wire.get("reporting_debt"), Mapping) else {}
    existing_by_study = (
        existing_server_debt.get("by_study")
        if isinstance(existing_server_debt.get("by_study"), Mapping) else {}
    )

    pub_records_all = extract_publication_records(
        wire, study_id=study_id, external_publications=external_publications,
    )
    pubs_by_study: dict[str, list[dict[str, Any]]] = {}
    for rec in pub_records_all:
        pubs_by_study.setdefault(str(rec["study_id"]), []).append(rec)

    by_study: dict[str, dict[str, Any]] = {}
    global_by_target: dict[str, dict[str, Any]] = {}
    all_open_obs: list[dict[str, Any]] = []
    all_pending_ids: list[str] = []
    all_admitted_ids: list[str] = []
    all_settled_ids: list[str] = []
    total_running = 0
    any_stale = False
    any_open = False
    worst_age: float | None = None
    eff_max_silence: float | None = None
    latest_pub_dt: datetime | None = None
    latest_pub_iso: str | None = None
    primary_target_ref: str | None = None
    primary_hint: str | None = None
    stale_severity_worst = "warning"

    for st_row in target_studies:
        sid = str(st_row["study_id"])
        rev_no = int(st_row.get("protocol_rev", 1) or 1)
        rev = revisions_by_key.get((sid, rev_no))
        merged_cfg = _merge_reporting_dict(reporting_config, rev)
        policy = resolve_reporting_policy(reporting_config, rev)
        configured_targets = _normalize_target_entries(merged_cfg)
        has_multi_targets = bool(configured_targets)
        target_spec_by_ref: dict[str, dict[str, object]] = {
            str(item["target_ref"]): item for item in configured_targets
        }
        server_study_meta = existing_by_study.get(sid) if isinstance(existing_by_study.get(sid), Mapping) else {}
        server_study_by_target = (
            server_study_meta.get("by_target")
            if isinstance(server_study_meta.get("by_target"), Mapping) else {}
        )

        study_obs = obs_by_study.get(sid, [])
        open_obs = [ob for ob in study_obs if str(ob.get("state") or "") in _ACTIVE_OBLIGATION_STATES]

        study_attempts = attempts_by_study.get(sid, [])
        running_atts = [
            att for att in study_attempts
            if str(att.get("state") or "") in _RUNNING_ATTEMPT_STATES
            or any(
                str(st.get("state") or "") in _RUNNING_STAGE_STATES and not st.get("termination_confirmed")
                for st in stages_by_att.get(str(att.get("attempt_id") or ""), ())
            )
        ]
        total_running += len(running_atts)

        study_pubs = pubs_by_study.get(sid, [])
        last_pub = study_pubs[-1] if study_pubs else None
        last_pub_dt: datetime | None = last_pub["_dt"] if last_pub is not None else None
        last_pub_iso: str | None = last_pub["published_at_utc"] if last_pub is not None else None
        if last_pub_dt is not None and (latest_pub_dt is None or last_pub_dt > latest_pub_dt):
            latest_pub_dt = last_pub_dt
            latest_pub_iso = last_pub_iso

        bucket_order: list[str | None] = []
        buckets: dict[str | None, dict[str, Any]] = {}

        def _ensure_bucket(tref: str | None) -> dict[str, Any]:
            key = tref.strip() if isinstance(tref, str) and tref.strip() else None
            if key not in buckets:
                bucket_order.append(key)
                buckets[key] = {
                    "target_ref": key,
                    "open_obs": [],
                    "running_atts": [],
                    "running_att_ids": set(),
                }
            return buckets[key]

        s_pending: list[str] = []
        s_admitted: list[str] = []
        s_settled: list[str] = []
        s_open_summaries: list[dict[str, Any]] = []
        highest_prio: str | None = None
        validation_failures = 0
        last_failure_reason: str | None = None

        for ob in open_obs:
            env = ob.get("envelope") if isinstance(ob.get("envelope"), Mapping) else {}
            ctx = env.get("context") if isinstance(env.get("context"), Mapping) else {}
            rcpt = ob.get("receipt") if isinstance(ob.get("receipt"), Mapping) else {}
            raw_p = ctx.get("pending_attempt_ids")
            raw_a = ctx.get("admitted_attempt_ids")
            raw_t = ctx.get("settled_attempt_ids")
            p_ids = _dedupe_str_list(raw_p if isinstance(raw_p, (list, tuple)) else ())
            a_ids = _dedupe_str_list(raw_a if isinstance(raw_a, (list, tuple)) else ())
            t_ids = _dedupe_str_list(raw_t if isinstance(raw_t, (list, tuple)) else ())
            for x in p_ids:
                if x not in s_pending:
                    s_pending.append(x)
            for x in a_ids:
                if x not in s_admitted:
                    s_admitted.append(x)
            for x in t_ids:
                if x not in s_settled:
                    s_settled.append(x)
            raw_ob_tref = ctx.get("target_ref")
            this_ob_tref = (
                raw_ob_tref.strip()
                if isinstance(raw_ob_tref, str) and raw_ob_tref.strip()
                else (policy.target_ref if not has_multi_targets else None)
            )
            _ensure_bucket(this_ob_tref)["open_obs"].append(ob)
            prio = str(ob.get("priority_class") or "should")
            if highest_prio is None or _PRIORITY_RANK.get(prio, 0) > _PRIORITY_RANK.get(highest_prio, 0):
                highest_prio = prio
            fail_reason: str | None = None
            if rcpt and rcpt.get("accepted") is False:
                validation_failures += 1
                fail_reason = str(rcpt.get("reason") or "Validation failed")
                last_failure_reason = fail_reason
            s_open_summaries.append({
                "obligation_id": str(ob.get("obligation_id") or ""),
                "study_id": sid,
                "state": str(ob.get("state") or ""),
                "priority_class": prio,
                "reason": str(ctx.get("reason") or "manual"),
                "reasons": list(ctx.get("reasons") or ()),
                "pending_attempt_ids": p_ids,
                "admitted_attempt_ids": a_ids,
                "settled_attempt_ids": t_ids,
                "target_ref": this_ob_tref,
                "target_id": ctx.get("target_id") or (
                    target_spec_by_ref[this_ob_tref]["id"]
                    if this_ob_tref and this_ob_tref in target_spec_by_ref else None
                ),
                "opened_at_utc": ctx.get("opened_at_utc"),
                "updated_at_utc": ctx.get("updated_at_utc"),
                "last_failure_reason": fail_reason,
                "description": ctx.get("description"),
            })

        for att in running_atts:
            aid = str(att.get("attempt_id") or "")
            exp = experiments_by_id.get(str(att.get("experiment_id") or ""))
            arm_name = str(
                (exp.get("arm_name") if isinstance(exp, Mapping) else None)
                or att.get("arm_name")
                or ""
            ) or None
            tags = extract_attempt_report_tags(attempt=att, experiment=exp, merged_cfg=merged_cfg)
            routed = resolve_report_targets(merged_cfg, sid, arm_name, tags=tags)
            for tspec in routed:
                raw_tr = tspec.get("target_ref")
                tref = raw_tr.strip() if isinstance(raw_tr, str) and raw_tr.strip() else None
                b = _ensure_bucket(tref)
                if aid not in b["running_att_ids"]:
                    b["running_att_ids"].add(aid)
                    b["running_atts"].append(att)

        for rec in study_pubs:
            p_tref = rec.get("target_ref")
            if isinstance(p_tref, str) and p_tref.strip():
                if p_tref.strip() in buckets or has_multi_targets or not buckets:
                    _ensure_bucket(p_tref.strip())

        if not buckets:
            study_level_targets = resolve_report_targets(
                merged_cfg, sid, None, tags=extract_attempt_report_tags(merged_cfg=merged_cfg),
            )
            for tspec in study_level_targets:
                raw_tr = tspec.get("target_ref")
                tref = raw_tr.strip() if isinstance(raw_tr, str) and raw_tr.strip() else None
                _ensure_bucket(tref)

        study_by_target: dict[str, dict[str, Any]] = {}
        bucket_results: list[dict[str, Any]] = []
        single_legacy_bucket = (not has_multi_targets) and len(buckets) == 1

        for b_tref in bucket_order:
            b = buckets[b_tref]
            b_open_obs: list[Mapping[str, object]] = b["open_obs"]
            b_running_atts: list[Mapping[str, object]] = b["running_atts"]
            b_has_running = bool(b_running_atts)
            tspec = target_spec_by_ref.get(b_tref) if b_tref is not None else None
            b_policy = policy_for_target(policy, tspec) if tspec is not None else policy

            if b_tref is None:
                b_pubs = list(study_pubs)
            elif single_legacy_bucket:
                b_pubs = [
                    rec for rec in study_pubs
                    if rec.get("target_ref") == b_tref or rec.get("target_ref") is None
                ]
            else:
                b_pubs = [rec for rec in study_pubs if rec.get("target_ref") == b_tref]
            b_last_pub = b_pubs[-1] if b_pubs else None
            b_last_pub_dt: datetime | None = b_last_pub["_dt"] if b_last_pub is not None else None
            b_last_pub_iso: str | None = b_last_pub["published_at_utc"] if b_last_pub is not None else None

            b_earliest_running_dt: datetime | None = None
            for att in b_running_atts:
                for st in stages_by_att.get(str(att.get("attempt_id") or ""), ()):
                    if str(st.get("state") or "") in _RUNNING_STAGE_STATES:
                        dt = _parse_iso_utc(st.get("started_at_utc"))
                        if dt is not None and (b_earliest_running_dt is None or dt < b_earliest_running_dt):
                            b_earliest_running_dt = dt

            b_pending: list[str] = []
            b_admitted: list[str] = []
            b_settled: list[str] = []
            b_earliest_open_dt: datetime | None = None
            b_ob_max_silence: float | None = None
            b_ob_has_validator = bool(b_policy.validator_cmd or b_policy.validator_script)
            b_ob_marked_stale = False
            b_target_id: str | None = str(tspec["id"]) if tspec is not None and tspec.get("id") else None

            for ob in b_open_obs:
                env = ob.get("envelope") if isinstance(ob.get("envelope"), Mapping) else {}
                ctx = env.get("context") if isinstance(env.get("context"), Mapping) else {}
                for x in _dedupe_str_list(
                    ctx.get("pending_attempt_ids") if isinstance(ctx.get("pending_attempt_ids"), (list, tuple)) else ()
                ):
                    if x not in b_pending:
                        b_pending.append(x)
                for x in _dedupe_str_list(
                    ctx.get("admitted_attempt_ids") if isinstance(ctx.get("admitted_attempt_ids"), (list, tuple)) else ()
                ):
                    if x not in b_admitted:
                        b_admitted.append(x)
                for x in _dedupe_str_list(
                    ctx.get("settled_attempt_ids") if isinstance(ctx.get("settled_attempt_ids"), (list, tuple)) else ()
                ):
                    if x not in b_settled:
                        b_settled.append(x)
                odt = _parse_iso_utc(ctx.get("opened_at_utc") or ctx.get("updated_at_utc"))
                if odt is not None and (b_earliest_open_dt is None or odt < b_earliest_open_dt):
                    b_earliest_open_dt = odt
                if b_ob_max_silence is None:
                    b_ob_max_silence = _finite_pos_float(ctx.get("max_silence_hours"))
                if ctx.get("validator_cmd") or ctx.get("validator_script"):
                    b_ob_has_validator = True
                if ctx.get("report_stale") is True:
                    b_ob_marked_stale = True
                if b_target_id is None and isinstance(ctx.get("target_id"), str) and ctx["target_id"].strip():
                    b_target_id = ctx["target_id"].strip()

            srv_t_meta = (
                server_study_by_target.get(b_tref)
                if b_tref is not None and isinstance(server_study_by_target.get(b_tref), Mapping)
                else {}
            )
            if tspec is not None:
                b_max_silence = b_policy.max_silence_hours
            else:
                b_max_silence = (
                    b_policy.max_silence_hours
                    if b_policy.max_silence_hours is not None
                    else (
                        b_ob_max_silence
                        if b_ob_max_silence is not None
                        else (
                            _finite_pos_float(srv_t_meta.get("max_silence_hours"))
                            if srv_t_meta
                            else _finite_pos_float(server_study_meta.get("max_silence_hours"))
                        )
                    )
                )

            b_age_hours: float | None = None
            if b_last_pub_dt is not None:
                b_age_hours = round(max(0.0, (ref_now - b_last_pub_dt).total_seconds() / 3600.0), 2)
            elif b_has_running and b_earliest_running_dt is not None:
                b_age_hours = round(max(0.0, (ref_now - b_earliest_running_dt).total_seconds() / 3600.0), 2)
            elif b_earliest_open_dt is not None:
                b_age_hours = round(max(0.0, (ref_now - b_earliest_open_dt).total_seconds() / 3600.0), 2)

            b_report_stale = bool(
                (b_has_running or bool(b_open_obs))
                and (
                    (b_max_silence is not None and b_age_hours is not None and b_age_hours >= b_max_silence)
                    or b_ob_marked_stale
                )
            )
            b_has_debt = bool(b_open_obs or b_report_stale)
            b_status = "REPORT_STALE" if b_report_stale else ("DEBT" if b_open_obs else "FRESH")
            b_hint = _remediation_hint(sid, b_tref, has_validator_cmd=b_ob_has_validator) if b_has_debt else None

            b_summary: dict[str, Any] = {
                "target_ref": b_tref,
                "target_id": b_target_id,
                "study_id": sid,
                "status": b_status,
                "has_debt": b_has_debt,
                "report_stale": b_report_stale,
                "stale_severity": b_policy.stale_severity,
                "pending_obligations_count": len(b_open_obs),
                "open_obligation_ids": [str(o.get("obligation_id") or "") for o in b_open_obs],
                "pending_attempt_ids": b_pending,
                "pending_admitted_attempts": b_admitted,
                "pending_settled_attempts": b_settled,
                "pending_admitted_count": len(b_admitted),
                "pending_settled_count": len(b_settled),
                "running_attempts_count": len(b_running_atts),
                "last_published_at_utc": b_last_pub_iso,
                "last_publication_version": b_last_pub["version"] if b_last_pub is not None else None,
                "last_publication_evidence_ref": b_last_pub["evidence_ref"] if b_last_pub is not None else None,
                "never_published": b_last_pub is None,
                "report_age_hours": b_age_hours,
                "max_silence_hours": b_max_silence,
                "hint": b_hint,
                "_last_pub_dt": b_last_pub_dt,
            }
            bucket_results.append(b_summary)

            if b_tref is not None:
                pub_entry = {k: v for k, v in b_summary.items() if k != "_last_pub_dt"}
                study_by_target[b_tref] = pub_entry
                g_entry = global_by_target.get(b_tref)
                if g_entry is None:
                    global_by_target[b_tref] = {
                        "target_ref": b_tref,
                        "target_id": b_target_id,
                        "studies": [sid],
                        "status": b_status,
                        "has_debt": b_has_debt,
                        "report_stale": b_report_stale,
                        "stale_severity": b_policy.stale_severity,
                        "pending_obligations_count": len(b_open_obs),
                        "pending_admitted_count": len(b_admitted),
                        "pending_settled_count": len(b_settled),
                        "running_attempts_count": len(b_running_atts),
                        "last_published_at_utc": b_last_pub_iso,
                        "last_publication_version": b_last_pub["version"] if b_last_pub is not None else None,
                        "never_published": b_last_pub is None,
                        "report_age_hours": b_age_hours,
                        "max_silence_hours": b_max_silence,
                        "hint": b_hint,
                        "_last_pub_dt": b_last_pub_dt,
                    }
                else:
                    if sid not in g_entry["studies"]:
                        g_entry["studies"].append(sid)
                    if b_target_id and not g_entry.get("target_id"):
                        g_entry["target_id"] = b_target_id
                    g_entry["pending_obligations_count"] += len(b_open_obs)
                    g_entry["pending_admitted_count"] += len(b_admitted)
                    g_entry["pending_settled_count"] += len(b_settled)
                    g_entry["running_attempts_count"] += len(b_running_atts)
                    if b_report_stale:
                        g_entry["report_stale"] = True
                        if b_policy.stale_severity == "error":
                            g_entry["stale_severity"] = "error"
                    if b_has_debt:
                        g_entry["has_debt"] = True
                    g_entry["status"] = (
                        "REPORT_STALE"
                        if g_entry["report_stale"]
                        else ("DEBT" if g_entry["pending_obligations_count"] > 0 else "FRESH")
                    )
                    if b_last_pub_dt is not None and (
                        g_entry["_last_pub_dt"] is None or b_last_pub_dt > g_entry["_last_pub_dt"]
                    ):
                        g_entry["_last_pub_dt"] = b_last_pub_dt
                        g_entry["last_published_at_utc"] = b_last_pub_iso
                        g_entry["last_publication_version"] = b_last_pub["version"]
                        g_entry["never_published"] = False
                    if b_age_hours is not None and (
                        g_entry["report_age_hours"] is None or b_age_hours > g_entry["report_age_hours"]
                    ):
                        g_entry["report_age_hours"] = b_age_hours
                    if b_max_silence is not None and (
                        g_entry["max_silence_hours"] is None or b_max_silence < g_entry["max_silence_hours"]
                    ):
                        g_entry["max_silence_hours"] = b_max_silence
                    if g_entry["hint"] is None and b_hint is not None:
                        g_entry["hint"] = b_hint

        stale_buckets = [b for b in bucket_results if b["report_stale"]]
        indebted_buckets = [b for b in bucket_results if b["has_debt"]]
        active_buckets = [b for b in bucket_results if b["running_attempts_count"] > 0 or b["has_debt"]]
        report_stale = bool(stale_buckets)
        has_debt = bool(open_obs or report_stale)
        s_status = "REPORT_STALE" if report_stale else ("DEBT" if open_obs else "FRESH")
        s_stale_sev = (
            "error"
            if any(b["stale_severity"] == "error" for b in stale_buckets)
            else policy.stale_severity
        )

        age_pool = stale_buckets or indebted_buckets or active_buckets or bucket_results
        age_vals = [float(b["report_age_hours"]) for b in age_pool if b["report_age_hours"] is not None]
        report_age_hours: float | None = max(age_vals) if age_vals else None

        sil_pool = stale_buckets or indebted_buckets or active_buckets or bucket_results
        sil_vals = [float(b["max_silence_hours"]) for b in sil_pool if b["max_silence_hours"] is not None]
        s_max_silence: float | None = min(sil_vals) if sil_vals else policy.max_silence_hours

        srv_target = server_study_meta.get("target_ref")
        srv_target_str = str(srv_target) if isinstance(srv_target, str) and srv_target else None
        primary_bucket = (
            stale_buckets[0]
            if stale_buckets
            else (indebted_buckets[0] if indebted_buckets else (bucket_results[0] if bucket_results else None))
        )
        s_target_ref = (
            (primary_bucket["target_ref"] if primary_bucket is not None else None)
            or policy.target_ref
            or srv_target_str
            or (last_pub["target_ref"] if last_pub is not None else None)
        )
        s_hint = (
            (primary_bucket["hint"] if primary_bucket is not None and primary_bucket.get("hint") else None)
            or next((b["hint"] for b in indebted_buckets if b.get("hint")), None)
        )

        by_study[sid] = {
            "study_id": sid,
            "status": s_status,
            "has_debt": has_debt,
            "report_stale": report_stale,
            "stale_severity": s_stale_sev,
            "auto_obligations": policy.auto_obligations,
            "pending_obligations_count": len(open_obs),
            "open_obligation_ids": [o["obligation_id"] for o in s_open_summaries],
            "highest_priority": highest_prio,
            "pending_attempt_ids": s_pending,
            "pending_admitted_attempts": s_admitted,
            "pending_settled_attempts": s_settled,
            "pending_admitted_count": len(s_admitted),
            "pending_settled_count": len(s_settled),
            "running_attempts_count": len(running_atts),
            "last_published_at_utc": last_pub_iso,
            "last_publication_version": last_pub["version"] if last_pub is not None else None,
            "last_publication_evidence_ref": last_pub["evidence_ref"] if last_pub is not None else None,
            "never_published": last_pub is None,
            "report_age_hours": report_age_hours,
            "max_silence_hours": s_max_silence,
            "target_ref": s_target_ref,
            "active_targets": list(study_by_target.keys()),
            "by_target": study_by_target,
            "validation_failures": validation_failures,
            "last_failure_reason": last_failure_reason,
            "hint": s_hint,
        }

        all_open_obs.extend(s_open_summaries)
        for x in s_pending:
            if x not in all_pending_ids:
                all_pending_ids.append(x)
        for x in s_admitted:
            if x not in all_admitted_ids:
                all_admitted_ids.append(x)
        for x in s_settled:
            if x not in all_settled_ids:
                all_settled_ids.append(x)
        if report_stale:
            any_stale = True
            if s_stale_sev == "error":
                stale_severity_worst = "error"
        if open_obs:
            any_open = True
        if report_age_hours is not None and (worst_age is None or report_age_hours > worst_age):
            worst_age = report_age_hours
        if s_max_silence is not None and (eff_max_silence is None or s_max_silence < eff_max_silence):
            eff_max_silence = s_max_silence
        if primary_target_ref is None and s_target_ref is not None:
            primary_target_ref = s_target_ref
        if primary_hint is None and s_hint is not None:
            primary_hint = s_hint

    clean_global_by_target: dict[str, dict[str, Any]] = {}
    for tref, g_entry in global_by_target.items():
        clean_global_by_target[tref] = {k: v for k, v in g_entry.items() if k != "_last_pub_dt"}
    stale_targets = [tref for tref, g in clean_global_by_target.items() if g.get("report_stale")]
    if stale_targets and primary_target_ref not in stale_targets:
        primary_target_ref = stale_targets[0]
        if clean_global_by_target[primary_target_ref].get("hint"):
            primary_hint = clean_global_by_target[primary_target_ref]["hint"]

    has_debt_overall = any_open or any_stale
    warning_code = "REPORT_STALE" if any_stale else ("REPORT_DEBT" if any_open else None)
    return {
        "status": "REPORT_STALE" if any_stale else ("DEBT" if any_open else "FRESH"),
        "has_debt": has_debt_overall,
        "report_stale": any_stale,
        "stale_severity": stale_severity_worst,
        "warning_code": warning_code,
        "pending_obligations_count": len(all_open_obs),
        "pending_admitted_count": len(all_admitted_ids),
        "pending_settled_count": len(all_settled_ids),
        "pending_attempt_ids": all_pending_ids,
        "pending_admitted_attempts": all_admitted_ids,
        "pending_settled_attempts": all_settled_ids,
        "running_attempts_count": total_running,
        "last_published_at_utc": latest_pub_iso,
        "report_age_hours": worst_age,
        "max_silence_hours": eff_max_silence,
        "target_ref": primary_target_ref,
        "active_targets": list(clean_global_by_target.keys()),
        "stale_targets": stale_targets,
        "by_target": clean_global_by_target,
        "open_obligations": all_open_obs,
        "by_study": by_study,
        "hint": primary_hint,
    }


def compact_reporting_debt_for_meter(debt: Mapping[str, object] | None) -> dict[str, object] | None:
    """Project reporting debt into a tiny bounded dictionary suitable for the 2048 B status meter."""
    if not isinstance(debt, Mapping):
        return None
    has_debt = bool(debt.get("has_debt"))
    report_stale = bool(debt.get("report_stale"))
    last_pub = debt.get("last_published_at_utc")
    max_sil = debt.get("max_silence_hours")
    by_target = debt.get("by_target") if isinstance(debt.get("by_target"), Mapping) else {}
    if not has_debt and not report_stale and last_pub is None and max_sil is None and not by_target:
        return None
    compact: dict[str, object] = {
        "status": str(debt.get("status") or ("REPORT_STALE" if report_stale else ("DEBT" if has_debt else "FRESH"))),
        "report_stale": report_stale,
        "open": int(debt.get("pending_obligations_count") or 0),
        "admitted": int(debt.get("pending_admitted_count") or 0),
        "settled": int(debt.get("pending_settled_count") or 0),
    }
    if debt.get("report_age_hours") is not None:
        compact["age_h"] = debt["report_age_hours"]
    if max_sil is not None:
        compact["max_h"] = max_sil
    if by_target:
        compact["targets"] = {
            str(tref)[:40]: str(tinfo.get("status") or "FRESH")
            for tref, tinfo in list(by_target.items())[:6]
            if isinstance(tinfo, Mapping)
        }
    return compact
