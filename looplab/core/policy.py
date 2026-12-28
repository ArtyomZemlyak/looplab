"""Deterministic admission rules and the closed blocking condition language."""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from math import isfinite
import operator
import re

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

    for block in blocks_spec:
        bid = str(block["id"])
        blabel = str(block["label"])
        b_checks: list[dict[str, object]] = []
        b_pass = b_fail = b_miss = 0
        req_fail = req_miss = 0
        for check in block["checks"]:  # type: ignore[union-attr]
            cid = str(check["id"])
            expr = str(check["expr"])
            req = bool(check["required"])
            req_metrics: tuple[str, ...] = check.get("required_metrics", ())  # type: ignore[assignment]
            req_base = bool(check.get("require_baseline", False))
            if req:
                required_check_ids.append(cid)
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
            else:
                passed = compile_strategy_predicate(expr)(context)
                if passed:
                    status = "PASS"
                    b_pass += 1
                    checks_passed += 1
                else:
                    status = "FAIL"
                    reason_str = f"predicate false ({observed})"
                    b_fail += 1
                    checks_failed += 1
                    if req:
                        req_fail += 1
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
        block_reports.append({
            "id": bid,
            "label": blabel,
            "status": b_status,
            "passed_count": b_pass,
            "failed_count": b_fail,
            "missing_count": b_miss,
            "total_count": len(b_checks),
            "checks": b_checks,
        })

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
