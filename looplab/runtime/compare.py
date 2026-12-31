"""Universal cross-study attempt comparison, comparability verification, and gate table formatting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import isfinite
from typing import Any

from looplab.core.policy import evaluate_gate_spec
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

_VALID_MEASUREMENTS = frozenset({"VALID_OBSERVED", "VALID_PROTECTED"})
_SUCCESS_STATES = frozenset({"SUCCEEDED", "REUSED"})


def _is_finite_number(value: object) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def _resolve_effective_attempt_metrics(
    wire: Mapping[str, Any],
    attempt: Mapping[str, Any],
    experiments_by_id: Mapping[str, Mapping[str, Any]],
) -> tuple[str, dict[str, int | float], dict[str, dict[str, Any]]]:
    """Collect verified primary + multi-contract metrics for one attempt (never inventing 0.0 for missing)."""
    study_id = str(attempt.get("study_id") or "")
    attempt_id = str(attempt.get("attempt_id") or "")
    exp = experiments_by_id.get(str(attempt.get("experiment_id") or ""), {})
    contract = exp.get("eval_contract") if isinstance(exp.get("eval_contract"), Mapping) else {}
    primary_cid = str(contract.get("eval_contract_id") or "")
    all_attempts = wire.get("attempts", ())
    all_stages = wire.get("stages", ())

    validity = str(attempt.get("measurement_validity") or "NOT_MEASURED")
    merged_metrics: dict[str, int | float] = {}
    raw_primary = attempt.get("metrics")
    if isinstance(raw_primary, Mapping):
        for k, v in raw_primary.items():
            if _is_finite_number(v):
                merged_metrics[str(k)] = v

    # Include child SubmitEval attempts on the same study
    child_evals = [
        row for row in all_attempts
        if isinstance(row, Mapping)
        and row.get("study_id") == study_id
        and row.get("attempt_kind") == "eval"
        and row.get("parent_attempt_id") == attempt_id
        and row.get("state") in _SUCCESS_STATES
    ]
    child_evals.sort(key=lambda r: (int(r.get("attempt_no", 1)), str(r.get("attempt_id", ""))))

    contracts_by_id: dict[str, dict[str, Any]] = {}
    rev_contracts_by_id: dict[str, Mapping[str, Any]] = {}
    att_rev_no = int(attempt.get("protocol_rev", 1) or 1)
    for rev_row in wire.get("revisions", ()):
        if (
            isinstance(rev_row, Mapping)
            and str(rev_row.get("study_id") or "") == study_id
            and int(rev_row.get("protocol_rev", 0) or 0) == att_rev_no
        ):
            for c_item in rev_row.get("eval_contracts", ()):
                if isinstance(c_item, Mapping) and c_item.get("eval_contract_id"):
                    rev_contracts_by_id[str(c_item["eval_contract_id"])] = c_item
            break
    if primary_cid and primary_cid not in rev_contracts_by_id and contract:
        rev_contracts_by_id[primary_cid] = contract

    # Deduplicate in-DAG stages by stage_id keeping max(run_no), then collect ALL score + benchmark stages.
    latest_stages_by_id: dict[str, Mapping[str, Any]] = {}
    stage_order_list: list[str] = []
    for st in all_stages:
        if not isinstance(st, Mapping) or st.get("attempt_id") != attempt_id:
            continue
        sid = str(st.get("stage_id") or "")
        if not sid:
            continue
        if sid not in latest_stages_by_id:
            stage_order_list.append(sid)
            latest_stages_by_id[sid] = st
        elif int(st.get("run_no", 1) or 1) >= int(latest_stages_by_id[sid].get("run_no", 1) or 1):
            latest_stages_by_id[sid] = st

    dedup_stages = [latest_stages_by_id[sid] for sid in stage_order_list]
    has_stage_contracts = any(
        st.get("role") in {"score", "benchmark"} and st.get("state") in _SUCCESS_STATES
        for st in dedup_stages
    )

    if primary_cid:
        contracts_by_id[primary_cid] = {
            "eval_contract_id": primary_cid,
            "closure_sha256": contract.get("closure_sha256"),
            "endpoint": contract.get("endpoint"),
            "direction": contract.get("direction", "max"),
            "measurement_validity": validity,
            "metrics": {} if has_stage_contracts else dict(merged_metrics),
        }

    # 1. Benchmark stages (SUCCEEDED or REUSED) contribute auxiliary/latency metrics without overriding score metrics.
    for st in dedup_stages:
        if st.get("role") != "benchmark" or st.get("state") not in _SUCCESS_STATES:
            continue
        st_metrics = st.get("metrics")
        if not isinstance(st_metrics, Mapping):
            continue
        clean_st = {str(k): v for k, v in st_metrics.items() if _is_finite_number(v)}
        if not clean_st:
            continue
        for k, v in clean_st.items():
            merged_metrics.setdefault(k, v)
        spec = st.get("spec")
        eval_ref = spec.get("evaluator_ref") if isinstance(spec, Mapping) else None
        if isinstance(eval_ref, str) and eval_ref.startswith("contract:"):
            cid = eval_ref.removeprefix("contract:")
            c_meta = rev_contracts_by_id.get(cid, {})
            prev_c = contracts_by_id.get(cid, {})
            prev_m = dict(prev_c.get("metrics") or {})
            for k, v in clean_st.items():
                prev_m.setdefault(k, v)
            contracts_by_id[cid] = {
                "eval_contract_id": cid,
                "closure_sha256": c_meta.get("closure_sha256") or prev_c.get("closure_sha256"),
                "endpoint": c_meta.get("endpoint") or prev_c.get("endpoint"),
                "direction": c_meta.get("direction") or prev_c.get("direction") or "max",
                "measurement_validity": prev_c.get("measurement_validity") or validity,
                "metrics": prev_m,
            }

    # 2. All score stages (SUCCEEDED or REUSED) contribute verified contract metrics; primary contract applied last.
    score_stages = [
        st for st in dedup_stages
        if st.get("role") == "score" and st.get("state") in _SUCCESS_STATES
    ]
    score_stages.sort(
        key=lambda st: (
            1 if (
                isinstance(st.get("spec"), Mapping)
                and st["spec"].get("evaluator_ref") == f"contract:{primary_cid}"
            ) else 0
        )
    )
    for st in score_stages:
        st_metrics = st.get("metrics")
        if not isinstance(st_metrics, Mapping):
            continue
        clean_st = {str(k): v for k, v in st_metrics.items() if _is_finite_number(v)}
        if not clean_st:
            continue
        merged_metrics.update(clean_st)
        if validity not in _VALID_MEASUREMENTS:
            validity = "VALID_OBSERVED"
        spec = st.get("spec")
        eval_ref = spec.get("evaluator_ref") if isinstance(spec, Mapping) else None
        if isinstance(eval_ref, str) and eval_ref.startswith("contract:"):
            cid = eval_ref.removeprefix("contract:")
            c_meta = rev_contracts_by_id.get(cid, {})
            prev_c = contracts_by_id.get(cid, {})
            merged_c_metrics = {**dict(prev_c.get("metrics") or {}), **clean_st}
            contracts_by_id[cid] = {
                "eval_contract_id": cid,
                "closure_sha256": c_meta.get("closure_sha256") or prev_c.get("closure_sha256"),
                "endpoint": c_meta.get("endpoint") or prev_c.get("endpoint"),
                "direction": c_meta.get("direction") or prev_c.get("direction") or "max",
                "measurement_validity": "VALID_OBSERVED" if validity not in _VALID_MEASUREMENTS else validity,
                "metrics": merged_c_metrics,
            }

    for child in child_evals:
        c_val = str(child.get("measurement_validity") or "NOT_MEASURED")
        c_exp = experiments_by_id.get(str(child.get("experiment_id") or ""), {})
        c_contract = c_exp.get("eval_contract") if isinstance(c_exp.get("eval_contract"), Mapping) else {}
        c_cid = str(c_contract.get("eval_contract_id") or "")
        c_raw = child.get("metrics") if isinstance(child.get("metrics"), Mapping) else {}
        c_clean = {str(k): v for k, v in c_raw.items() if _is_finite_number(v)}
        if c_val in _VALID_MEASUREMENTS:
            if c_cid == primary_cid or validity not in _VALID_MEASUREMENTS:
                validity = c_val
            merged_metrics.update(c_clean)
        if c_cid:
            contracts_by_id[c_cid] = {
                "eval_contract_id": c_cid,
                "closure_sha256": c_contract.get("closure_sha256"),
                "endpoint": c_contract.get("endpoint"),
                "direction": c_contract.get("direction", "max"),
                "measurement_validity": c_val,
                "metrics": c_clean,
            }

    return validity, merged_metrics, contracts_by_id


def resolve_cross_study_attempt(
    snapshot: object,
    ref: str,
    *,
    default_study_id: str | None = None,
) -> dict[str, Any]:
    """Resolve '<study_id>:<attempt_or_arm>' or '<attempt_or_arm>' across all studies in a namespace snapshot."""
    wire = d.to_wire(snapshot) if not isinstance(snapshot, Mapping) else snapshot
    if not isinstance(wire, Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Snapshot must serialize to a mapping")
    token = str(ref or "").strip()
    if not token:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Attempt reference must be non-empty")

    explicit_study: str | None = None
    target_token = token
    if ":" in token:
        lhs, _, rhs = token.partition(":")
        if lhs.strip() and rhs.strip():
            explicit_study = lhs.strip()
            target_token = rhs.strip()

    all_attempts = [row for row in wire.get("attempts", ()) if isinstance(row, Mapping)]
    exps_by_id = {
        str(row["experiment_id"]): row
        for row in wire.get("experiments", ())
        if isinstance(row, Mapping) and row.get("experiment_id")
    }

    def _arm_of(row: Mapping[str, Any]) -> str:
        exp = exps_by_id.get(str(row.get("experiment_id") or ""), {})
        return str(row.get("arm_name") or exp.get("arm_name") or "")

    def _search(pool: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        exact_id = [r for r in pool if r.get("attempt_id") == target_token]
        if exact_id:
            return exact_id
        by_arm = [
            r for r in pool
            if _arm_of(r) == target_token and r.get("attempt_kind") != "eval"
            and r.get("state") != "SUPERSEDED"
        ]
        if by_arm:
            settled = [r for r in by_arm if r.get("state") in _SUCCESS_STATES]
            chosen_pool = settled or by_arm
            best = max(chosen_pool, key=lambda r: (int(r.get("attempt_no", 1)), str(r.get("attempt_id", ""))))
            return [best]
        if len(target_token) >= 4:
            pref = [
                r for r in pool
                if str(r.get("attempt_id", "")).startswith(target_token)
                or _arm_of(r) == target_token
            ]
            if pref:
                return pref
        return []

    if explicit_study is not None:
        scoped_pool = [r for r in all_attempts if r.get("study_id") == explicit_study]
        matches = _search(scoped_pool)
    elif default_study_id is not None:
        scoped_pool = [r for r in all_attempts if r.get("study_id") == default_study_id]
        matches = _search(scoped_pool)
        if not matches:
            matches = _search(all_attempts)
    else:
        matches = _search(all_attempts)

    if not matches:
        scope_hint = f" in study {explicit_study!r}" if explicit_study else ""
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Attempt or arm {ref!r} not found{scope_hint}")
    if len(matches) > 1:
        ids = [f"{m.get('study_id')}:{m.get('attempt_id')}" for m in matches[:5]]
        raise ProtocolError(
            ErrorCode.INVALID_REQUEST,
            f"Ambiguous attempt reference {ref!r} matches {len(matches)} attempts ({', '.join(ids)})",
        )
    return dict(matches[0])


def compare_attempts(
    snapshot: object,
    target_refs: Sequence[str] = (),
    *,
    anchor_ref: str | None = None,
    default_study_id: str | None = None,
    metrics: Sequence[str] | None = None,
    gate_spec: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """Build a universal cross-study comparison matrix with comparability warnings and optional gate verdicts."""
    wire = d.to_wire(snapshot) if not isinstance(snapshot, Mapping) else snapshot
    if not isinstance(wire, Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Snapshot must serialize to a mapping")
    experiments_by_id = {
        str(row["experiment_id"]): row
        for row in wire.get("experiments", ())
        if isinstance(row, Mapping) and row.get("experiment_id")
    }
    revisions_by_key = {
        (str(row.get("study_id")), int(row.get("protocol_rev", 0))): row
        for row in wire.get("revisions", ())
        if isinstance(row, Mapping)
    }

    resolved_targets: list[dict[str, Any]] = []
    if target_refs:
        for ref in target_refs:
            resolved_targets.append(
                resolve_cross_study_attempt(wire, ref, default_study_id=default_study_id),
            )
    else:
        study_scope = default_study_id
        if study_scope is None:
            studies = [r for r in wire.get("studies", ()) if isinstance(r, Mapping)]
            if len(studies) == 1:
                study_scope = str(studies[0]["study_id"])
        pool = [
            dict(r) for r in wire.get("attempts", ())
            if isinstance(r, Mapping)
            and (study_scope is None or r.get("study_id") == study_scope)
            and r.get("attempt_kind") != "eval"
            and r.get("state") != "SUPERSEDED"
        ]
        resolved_targets.extend(pool)

    anchor_row: dict[str, Any] | None = None
    if anchor_ref is not None and str(anchor_ref).strip():
        anchor_row = resolve_cross_study_attempt(wire, str(anchor_ref), default_study_id=default_study_id)
    elif len(resolved_targets) >= 2:
        # Auto-detect control experiment anchor within study if declared
        first_exp = experiments_by_id.get(str(resolved_targets[0].get("experiment_id") or ""), {})
        ctrl_exp_id = first_exp.get("control_exp_id")
        if ctrl_exp_id:
            anchor_row = next(
                (r for r in resolved_targets if r.get("experiment_id") == ctrl_exp_id),
                None,
            )

    def _enrich_closure(att: Mapping[str, Any], contracts_map: dict[str, dict[str, Any]]) -> None:
        rev = revisions_by_key.get((str(att.get("study_id")), int(att.get("protocol_rev", 1))))
        if not isinstance(rev, Mapping):
            return
        for c_item in rev.get("eval_contracts", ()):
            if not isinstance(c_item, Mapping):
                continue
            cid = str(c_item.get("eval_contract_id") or "")
            if cid in contracts_map:
                if not contracts_map[cid].get("closure_sha256"):
                    contracts_map[cid]["closure_sha256"] = c_item.get("closure_sha256")
                if not contracts_map[cid].get("endpoint"):
                    contracts_map[cid]["endpoint"] = c_item.get("endpoint")
                if c_item.get("direction"):
                    contracts_map[cid]["direction"] = c_item.get("direction")

    anchor_summary: dict[str, Any] | None = None
    anchor_metrics: dict[str, int | float] = {}
    anchor_contracts: dict[str, dict[str, Any]] = {}
    metric_directions: dict[str, str] = {}
    if anchor_row is not None:
        a_val, anchor_metrics, anchor_contracts = _resolve_effective_attempt_metrics(
            wire, anchor_row, experiments_by_id,
        )
        _enrich_closure(anchor_row, anchor_contracts)
        for c_info in anchor_contracts.values():
            ep = c_info.get("endpoint")
            if isinstance(ep, str) and ep:
                metric_directions[ep] = str(c_info.get("direction") or "max")
        a_exp = experiments_by_id.get(str(anchor_row.get("experiment_id") or ""), {})
        a_contract = a_exp.get("eval_contract") if isinstance(a_exp.get("eval_contract"), Mapping) else {}
        anchor_summary = {
            "study_id": anchor_row.get("study_id"),
            "attempt_id": anchor_row.get("attempt_id"),
            "arm_name": anchor_row.get("arm_name") or a_exp.get("arm_name") or anchor_row.get("attempt_id"),
            "state": anchor_row.get("state"),
            "eval_contract_id": a_contract.get("eval_contract_id"),
            "closure_sha256": a_contract.get("closure_sha256"),
            "eval_contracts": anchor_contracts,
            "measurement_validity": a_val,
            "scientific_assessment": anchor_row.get("scientific_assessment", "PENDING"),
            "metrics": anchor_metrics,
        }

    raw_rows: list[tuple[dict[str, Any], str, dict[str, int | float], dict[str, dict[str, Any]]]] = []
    discovered_metrics: list[str] = list(anchor_metrics.keys())
    for att in resolved_targets:
        t_val, t_metrics, t_contracts = _resolve_effective_attempt_metrics(wire, att, experiments_by_id)
        _enrich_closure(att, t_contracts)
        for c_info in t_contracts.values():
            ep = c_info.get("endpoint")
            if isinstance(ep, str) and ep:
                metric_directions.setdefault(ep, str(c_info.get("direction") or "max"))
        for mk in t_metrics:
            if mk not in discovered_metrics:
                discovered_metrics.append(mk)
        raw_rows.append((att, t_val, t_metrics, t_contracts))

    if metrics:
        selected_metrics = [str(m).strip() for m in metrics if str(m).strip()]
    else:
        selected_metrics = sorted(discovered_metrics)

    warnings: list[str] = []
    if anchor_summary is not None and anchor_summary["measurement_validity"] not in _VALID_MEASUREMENTS:
        warnings.append(
            f"Anchor {anchor_summary['study_id']}:{anchor_summary['attempt_id']} has measurement_validity="
            f"{anchor_summary['measurement_validity']!r} (not verified)."
        )

    rows_out: list[dict[str, Any]] = []
    for att, t_val, t_metrics, t_contracts in raw_rows:
        t_exp = experiments_by_id.get(str(att.get("experiment_id") or ""), {})
        t_contract = t_exp.get("eval_contract") if isinstance(t_exp.get("eval_contract"), Mapping) else {}
        t_cid = str(t_contract.get("eval_contract_id") or "")
        t_closure = t_contract.get("closure_sha256")
        row_warnings: list[str] = []
        if t_val not in _VALID_MEASUREMENTS:
            msg = (
                f"Attempt {att.get('study_id')}:{att.get('attempt_id')} has measurement_validity={t_val!r}."
            )
            row_warnings.append(msg)
            warnings.append(msg)
        # Warn if non-contract stages (e.g. role='eval' with custom argv) emitted metrics not covered by score/benchmark
        verified_keys: set[str] = set()
        for c_entry in t_contracts.values():
            if isinstance(c_entry.get("metrics"), Mapping):
                verified_keys.update(str(k) for k in c_entry["metrics"])
        for st in wire.get("stages", ()):
            if (
                isinstance(st, Mapping)
                and st.get("attempt_id") == att.get("attempt_id")
                and st.get("state") in _SUCCESS_STATES
                and st.get("role") == "benchmark"
                and isinstance(st.get("metrics"), Mapping)
            ):
                verified_keys.update(str(k) for k, v in st["metrics"].items() if _is_finite_number(v))
        unverified_eval_stages: list[str] = []
        for st in wire.get("stages", ()):
            if not isinstance(st, Mapping) or st.get("attempt_id") != att.get("attempt_id"):
                continue
            if st.get("state") not in _SUCCESS_STATES:
                continue
            if st.get("role") in {"eval", "postprocess"} and isinstance(st.get("metrics"), Mapping):
                if any(_is_finite_number(v) and str(k) not in verified_keys for k, v in st["metrics"].items()):
                    sid_name = str(st.get("stage_id") or st.get("role"))
                    if sid_name not in unverified_eval_stages:
                        unverified_eval_stages.append(sid_name)
        if unverified_eval_stages:
            msg = (
                f"Attempt {att.get('study_id')}:{att.get('attempt_id')} has unverified metrics from non-contract "
                f"stage(s) {unverified_eval_stages}; use role='score' with evaluator_ref for contract guarantees."
            )
            row_warnings.append(msg)
            warnings.append(msg)
        if anchor_summary is not None and anchor_summary["attempt_id"] != att.get("attempt_id"):
            shared_cids = set(t_contracts) & set(anchor_contracts)
            if not shared_cids:
                msg = (
                    f"Contract mismatch between {att.get('study_id')}:{att.get('attempt_id')} ({t_cid!r}) and "
                    f"anchor {anchor_summary['study_id']}:{anchor_summary['attempt_id']} "
                    f"({anchor_summary['eval_contract_id']!r})."
                )
                row_warnings.append(msg)
                warnings.append(msg)
            else:
                for scid in sorted(shared_cids):
                    c1 = t_contracts[scid].get("closure_sha256")
                    c2 = anchor_contracts[scid].get("closure_sha256")
                    if c1 and c2 and c1 != c2:
                        msg = (
                            f"Evaluator closure_sha256 drift on contract {scid!r} between "
                            f"{att.get('study_id')}:{att.get('attempt_id')} ({str(c1)[:12]}) and anchor "
                            f"({str(c2)[:12]})."
                        )
                        row_warnings.append(msg)
                        warnings.append(msg)

        metric_cells: dict[str, dict[str, Any]] = {}
        for mk in selected_metrics:
            val = t_metrics.get(mk) if mk in t_metrics else None
            delta: int | float | None = None
            improvement: int | float | None = None
            if val is not None and anchor_summary is not None and mk in anchor_metrics:
                raw_d = val - anchor_metrics[mk]
                if _is_finite_number(raw_d):
                    delta = round(float(raw_d), 8) if isinstance(raw_d, float) else raw_d
                    direction = metric_directions.get(mk, "max")
                    imp = -raw_d if direction == "min" else raw_d
                    improvement = round(float(imp), 8) if isinstance(imp, float) else imp
            metric_cells[mk] = {
                "value": val,
                "delta_vs_anchor": delta,
                "signed_improvement": improvement,
            }

        gate_result: dict[str, Any] | None = None
        if gate_spec is not None:
            gate_result = evaluate_gate_spec(
                gate_spec,
                candidate_metrics=t_metrics,
                baseline_metrics=anchor_metrics if anchor_summary is not None else None,
                measurement_validity=t_val,
            )

        rows_out.append({
            "study_id": att.get("study_id"),
            "attempt_id": att.get("attempt_id"),
            "arm_name": att.get("arm_name") or t_exp.get("arm_name") or att.get("attempt_id"),
            "state": att.get("state"),
            "eval_contract_id": t_cid,
            "closure_sha256": t_closure,
            "eval_contracts": t_contracts,
            "measurement_validity": t_val,
            "scientific_assessment": att.get("scientific_assessment", "PENDING"),
            "implementation_assessment": att.get("implementation_assessment", "NOT_CHECKED"),
            "is_anchor": bool(anchor_summary and anchor_summary["attempt_id"] == att.get("attempt_id")),
            "metrics": metric_cells,
            "comparability_warnings": row_warnings,
            **({"gate_evaluation": gate_result} if gate_result is not None else {}),
        })

    return {
        "schema": "looplab.comparison/v1",
        "anchor": anchor_summary,
        "metrics": selected_metrics,
        "metric_directions": metric_directions,
        "rows": rows_out,
        "comparability_warnings": list(dict.fromkeys(warnings)),
    }


def _fmt_num(val: object, *, signed: bool = False) -> str:
    if val is None or not _is_finite_number(val):
        return "—"
    if type(val) is int:
        return f"{val:+d}" if signed else str(val)
    fval = float(val)
    if abs(fval) >= 100.0:
        return f"{fval:+.2f}" if signed else f"{fval:.2f}"
    return f"{fval:+.4f}" if signed else f"{fval:.4f}"


def _select_display_metrics(
    report: Mapping[str, Any], max_cols: int | None,
) -> tuple[list[str], int]:
    all_metrics = [str(m) for m in (report.get("metrics") or ())]
    if max_cols is None or max_cols <= 0 or len(all_metrics) <= max_cols:
        return all_metrics, 0
    priority: list[str] = []
    directions = report.get("metric_directions")
    if isinstance(directions, Mapping):
        for ep in directions:
            s_ep = str(ep)
            if s_ep in all_metrics and s_ep not in priority:
                priority.append(s_ep)
    for row in report.get("rows") or ():
        if not isinstance(row, Mapping):
            continue
        ge = row.get("gate_evaluation")
        if isinstance(ge, Mapping):
            for cl in ge.get("clauses") or ():
                if isinstance(cl, Mapping):
                    pred = str(cl.get("predicate") or "")
                    for cand in all_metrics:
                        if cand in pred and cand not in priority:
                            priority.append(cand)
        ec_map = row.get("eval_contracts")
        if isinstance(ec_map, Mapping):
            for c_info in ec_map.values():
                if isinstance(c_info, Mapping) and c_info.get("endpoint"):
                    ep_name = str(c_info["endpoint"])
                    if ep_name in all_metrics and ep_name not in priority:
                        priority.append(ep_name)
    for mk in all_metrics:
        if any(tok in mk.lower() for tok in ("latency", "sla", "ms", "p95", "p99", "score")) and mk not in priority:
            priority.append(mk)
    for mk in all_metrics:
        if mk not in priority:
            priority.append(mk)
    chosen = priority[:max_cols]
    return chosen, max(0, len(all_metrics) - len(chosen))


def format_comparison_table(report: Mapping[str, Any], *, max_cols: int | None = None) -> str:
    """Render an aligned human-readable ASCII comparison table (preserving '—' for null metrics)."""
    metric_names, omitted_count = _select_display_metrics(report, max_cols)
    rows = [r for r in (report.get("rows") or ()) if isinstance(r, Mapping)]
    anchor = report.get("anchor") if isinstance(report.get("anchor"), Mapping) else None
    has_gate = any("gate_evaluation" in r for r in rows)

    headers = ["STUDY", "ARM / ATTEMPT", "STATE", "VALIDITY", "VERDICT"]
    if has_gate:
        headers.append("GATE")
    for mk in metric_names:
        headers.append(mk)
        if anchor is not None:
            headers.append(f"Δ({mk})")

    table_rows: list[list[str]] = []
    if anchor is not None and not any(r.get("attempt_id") == anchor.get("attempt_id") for r in rows):
        a_cells = [
            str(anchor.get("study_id") or "—"),
            f"{anchor.get('arm_name')} [anchor]",
            str(anchor.get("state") or "—"),
            str(anchor.get("measurement_validity") or "—"),
            str(anchor.get("scientific_assessment") or "—"),
        ]
        if has_gate:
            a_cells.append("ANCHOR")
        a_m = anchor.get("metrics") if isinstance(anchor.get("metrics"), Mapping) else {}
        for mk in metric_names:
            a_cells.append(_fmt_num(a_m.get(mk)))
            a_cells.append("0.0000" if mk in a_m else "—")
        table_rows.append(a_cells)

    for row in rows:
        label = str(row.get("arm_name") or row.get("attempt_id") or "—")
        if row.get("is_anchor"):
            label = f"{label} [anchor]"
        cells = [
            str(row.get("study_id") or "—"),
            label,
            str(row.get("state") or "—"),
            str(row.get("measurement_validity") or "—"),
            str(row.get("scientific_assessment") or "—"),
        ]
        if has_gate:
            ge = row.get("gate_evaluation")
            cells.append(str(ge.get("status") if isinstance(ge, Mapping) else "—"))
        m_map = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
        for mk in metric_names:
            cell = m_map.get(mk) if isinstance(m_map.get(mk), Mapping) else {}
            cells.append(_fmt_num(cell.get("value")))
            if anchor is not None:
                cells.append(_fmt_num(cell.get("delta_vs_anchor"), signed=True))
        table_rows.append(cells)

    if not table_rows:
        return "(no attempts matched for comparison)"

    widths = [len(h) for h in headers]
    for tr in table_rows:
        for i, col in enumerate(tr):
            if len(col) > widths[i]:
                widths[i] = len(col)

    lines = [
        "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)),
        "  ".join("-" * widths[i] for i in range(len(headers))),
    ]
    for tr in table_rows:
        lines.append("  ".join(col.ljust(widths[i]) for i, col in enumerate(tr)))
    warns = report.get("comparability_warnings") or ()
    if omitted_count > 0:
        lines.append(
            f"(+{omitted_count} more metrics omitted; pass --all-metrics or --metrics <m1,m2> to view specific columns)"
        )
    if warns:
        lines.append("")
        for w in warns:
            lines.append(f"WARNING: {w}")
    return "\n".join(lines)


def format_comparison_markdown(report: Mapping[str, Any], *, max_cols: int | None = None) -> str:
    """Render a GitHub-flavored Markdown comparison table (preserving '—' for null metrics)."""
    metric_names, omitted_count = _select_display_metrics(report, max_cols)
    rows = [r for r in (report.get("rows") or ()) if isinstance(r, Mapping)]
    anchor = report.get("anchor") if isinstance(report.get("anchor"), Mapping) else None
    has_gate = any("gate_evaluation" in r for r in rows)

    headers = ["Study", "Arm", "State", "Validity", "Verdict"]
    if has_gate:
        headers.append("Gate")
    for mk in metric_names:
        headers.append(f"`{mk}`")
        if anchor is not None:
            headers.append(f"`Δ {mk}`")

    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]

    if anchor is not None and not any(r.get("attempt_id") == anchor.get("attempt_id") for r in rows):
        a_cells = [
            f"`{anchor.get('study_id')}`",
            f"**{anchor.get('arm_name')}** *(anchor)*",
            str(anchor.get("state") or "—"),
            f"`{anchor.get('measurement_validity')}`",
            str(anchor.get("scientific_assessment") or "—"),
        ]
        if has_gate:
            a_cells.append("`ANCHOR`")
        a_m = anchor.get("metrics") if isinstance(anchor.get("metrics"), Mapping) else {}
        for mk in metric_names:
            a_cells.append(_fmt_num(a_m.get(mk)))
            a_cells.append("`0.0000`" if mk in a_m else "—")
        lines.append("| " + " | ".join(a_cells) + " |")

    for row in rows:
        label = f"**{row.get('arm_name')}**"
        if row.get("is_anchor"):
            label += " *(anchor)*"
        cells = [
            f"`{row.get('study_id')}`",
            label,
            str(row.get("state") or "—"),
            f"`{row.get('measurement_validity')}`",
            str(row.get("scientific_assessment") or "—"),
        ]
        if has_gate:
            ge = row.get("gate_evaluation")
            cells.append(f"`{ge.get('status')}`" if isinstance(ge, Mapping) else "—")
        m_map = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
        for mk in metric_names:
            cell = m_map.get(mk) if isinstance(m_map.get(mk), Mapping) else {}
            cells.append(_fmt_num(cell.get("value")))
            if anchor is not None:
                cells.append(_fmt_num(cell.get("delta_vs_anchor"), signed=True))
        lines.append("| " + " | ".join(cells) + " |")

    warns = report.get("comparability_warnings") or ()
    if omitted_count > 0:
        lines.extend([
            "",
            f"*+{omitted_count} more metrics omitted; pass `--all-metrics` or `--metrics <m1,m2>` to expand.*",
        ])
    if warns:
        lines.append("")
        for w in warns:
            lines.append(f"> **Comparability Warning:** {w}")
    return "\n".join(lines)


def _extract_clause_metric_name(predicate: str, known_metrics: Sequence[str]) -> str | None:
    best: str | None = None
    for cand in sorted(known_metrics, key=len, reverse=True):
        if cand and cand in predicate:
            best = cand
            break
    return best


def format_comparison_gate_matrix(
    report: Mapping[str, Any],
    *,
    gate_spec: Mapping[str, object] | None = None,
) -> str:
    """Render a transposed Markdown gate matrix (rows = gate checks/metrics grouped by block, cols = arms)."""
    rows = [r for r in (report.get("rows") or ()) if isinstance(r, Mapping)]
    if not rows:
        return "(no attempts matched for comparison)"
    anchor = report.get("anchor") if isinstance(report.get("anchor"), Mapping) else None
    all_metrics = [str(m) for m in (report.get("metrics") or ())]
    candidate_rows = [
        r for r in rows
        if anchor is None or r.get("attempt_id") != anchor.get("attempt_id")
    ]
    if not candidate_rows:
        candidate_rows = rows

    has_gate = gate_spec is not None or any(isinstance(r.get("gate_evaluation"), Mapping) for r in rows)
    headers: list[str] = ["Block", "Check / Metric"]
    if has_gate:
        headers.append("Predicate")
    if anchor is not None:
        headers.append(f"**{anchor.get('arm_name')}** *(anchor)*")
    for cand in candidate_rows:
        headers.append(f"**{cand.get('arm_name')}**")

    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]

    # Summary row for Validity and Overall Gate Verdict
    val_row = ["Summary", "**Validity**"]
    if has_gate:
        val_row.append("`VALID_OBSERVED`")
    if anchor is not None:
        val_row.append(f"`{anchor.get('measurement_validity') or '—'}`")
    for cand in candidate_rows:
        val_row.append(f"`{cand.get('measurement_validity') or '—'}`")
    lines.append("| " + " | ".join(val_row) + " |")

    if has_gate:
        gate_row = ["Summary", "**Gate Status**", "all blocks"]
        if anchor is not None:
            gate_row.append("`ANCHOR`")
        for cand in candidate_rows:
            ge = cand.get("gate_evaluation")
            if isinstance(ge, Mapping):
                st = ge.get("status", "—")
                p_cnt = ge.get("passed_count", 0)
                f_cnt = ge.get("failed_count", 0)
                m_cnt = ge.get("missing_count", 0)
                lb_tot = int(ge.get("layer_b_total") or 0)
                if lb_tot > 0:
                    la_p = ge.get("layer_a_passed", 0)
                    la_t = ge.get("layer_a_total", 0)
                    lb_p = ge.get("layer_b_passed", 0)
                    gate_row.append(f"**`{st}`** (A:{la_p}/{la_t} B:{lb_p}/{lb_tot}; {p_cnt}P/{f_cnt}F/{m_cnt}M)")
                else:
                    gate_row.append(f"**`{st}`** ({p_cnt}P/{f_cnt}F/{m_cnt}M)")
            else:
                gate_row.append("—")
        lines.append("| " + " | ".join(gate_row) + " |")

    spec_clauses: list[Mapping[str, Any]] = []
    if isinstance(gate_spec, Mapping) and isinstance(gate_spec.get("clauses"), Sequence):
        spec_clauses = [c for c in gate_spec["clauses"] if isinstance(c, Mapping)]
    elif has_gate:
        first_ge = next(
            (r["gate_evaluation"] for r in candidate_rows if isinstance(r.get("gate_evaluation"), Mapping)),
            None,
        )
        if isinstance(first_ge, Mapping) and isinstance(first_ge.get("clauses"), Sequence):
            spec_clauses = [c for c in first_ge["clauses"] if isinstance(c, Mapping)]

    anchor_m = anchor.get("metrics") if (anchor is not None and isinstance(anchor.get("metrics"), Mapping)) else {}
    if spec_clauses:
        for cl_spec in spec_clauses:
            cid = str(cl_spec.get("id") or "clause")
            block = str(cl_spec.get("block") or cl_spec.get("layer") or "Gate")
            pred = str(cl_spec.get("predicate") or cl_spec.get("expr") or "")
            m_name = str(cl_spec.get("metric") or "") or _extract_clause_metric_name(pred, all_metrics) or ""
            label = f"`{cid}` (`{m_name}`)" if (m_name and m_name != cid) else f"`{cid}`"
            cells = [block, label, f"`{pred}`" if pred else "—"]
            if anchor is not None:
                cells.append(_fmt_num(anchor_m.get(m_name)) if m_name else "—")
            for cand in candidate_rows:
                c_m_map = cand.get("metrics") if isinstance(cand.get("metrics"), Mapping) else {}
                m_cell = c_m_map.get(m_name) if (m_name and isinstance(c_m_map.get(m_name), Mapping)) else {}
                v_txt = _fmt_num(m_cell.get("value")) if m_name else ""
                d_val = m_cell.get("delta_vs_anchor") if m_name else None
                d_txt = f" ({_fmt_num(d_val, signed=True)})" if (anchor is not None and d_val is not None) else ""
                ge = cand.get("gate_evaluation")
                cl_status = "—"
                if isinstance(ge, Mapping) and isinstance(ge.get("clauses"), Sequence):
                    matched_cl = next(
                        (item for item in ge["clauses"] if isinstance(item, Mapping) and str(item.get("id")) == cid),
                        None,
                    )
                    if matched_cl is not None:
                        cl_status = str(matched_cl.get("status") or "—")
                cell_str = f"{v_txt}{d_txt} **`{cl_status}`**".strip() if v_txt else f"**`{cl_status}`**"
                cells.append(cell_str)
            lines.append("| " + " | ".join(cells) + " |")
    else:
        for mk in all_metrics:
            cells = ["Metrics", f"`{mk}`"]
            if has_gate:
                cells.append("—")
            if anchor is not None:
                cells.append(_fmt_num(anchor_m.get(mk)))
            for cand in candidate_rows:
                c_m_map = cand.get("metrics") if isinstance(cand.get("metrics"), Mapping) else {}
                m_cell = c_m_map.get(mk) if isinstance(c_m_map.get(mk), Mapping) else {}
                v_txt = _fmt_num(m_cell.get("value"))
                d_val = m_cell.get("delta_vs_anchor")
                d_txt = f" ({_fmt_num(d_val, signed=True)})" if (anchor is not None and d_val is not None) else ""
                cells.append(f"{v_txt}{d_txt}")
            lines.append("| " + " | ".join(cells) + " |")

    warns = report.get("comparability_warnings") or ()
    if warns:
        lines.append("")
        for w in warns:
            lines.append(f"> **Comparability Warning:** {w}")
    return "\n".join(lines)


def build_leaderboard(
    snapshot: object,
    *,
    study_id: str | None = None,
    anchor_ref: str | None = None,
    sort_by: str | None = None,
    direction: str | None = None,
    gate_spec: Mapping[str, object] | None = None,
    include_partial_valid: bool = False,
    limit: int = 30,
) -> dict[str, Any]:
    """Rank VALID_OBSERVED / VALID_PROTECTED attempts using compare_attempts(), optionally including partial-valid."""
    wire = d.to_wire(snapshot) if not isinstance(snapshot, Mapping) else snapshot
    if not isinstance(wire, Mapping):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Snapshot must serialize to a mapping")
    if direction is not None and direction not in {"max", "min"}:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "direction must be 'max' or 'min'")

    eff_study = study_id
    if eff_study is None:
        studies = [r for r in wire.get("studies", ()) if isinstance(r, Mapping) and r.get("study_id")]
        if len(studies) == 1:
            eff_study = str(studies[0]["study_id"])

    candidate_pool = [
        r for r in wire.get("attempts", ())
        if isinstance(r, Mapping)
        and r.get("attempt_kind") != "eval"
        and r.get("state") != "SUPERSEDED"
        and (eff_study is None or r.get("study_id") == eff_study)
    ]
    if not candidate_pool:
        return {
            "schema": "looplab.leaderboard/v1",
            "study_id": eff_study,
            "sort_by": sort_by,
            "direction": direction or "max",
            "include_partial_valid": bool(include_partial_valid),
            "hidden_partial_valid_count": 0,
            "anchor": None,
            "count": 0,
            "total_matched": 0,
            "entries": [],
            "comparability_warnings": [],
        }

    target_refs = [
        f"{r.get('study_id')}:{r.get('attempt_id')}" if eff_study is None else str(r.get("attempt_id"))
        for r in candidate_pool
    ]
    comp = compare_attempts(
        wire,
        target_refs,
        anchor_ref=anchor_ref,
        default_study_id=eff_study,
        gate_spec=gate_spec,
    )

    stages_by_att: dict[str, list[Mapping[str, Any]]] = {}
    for st in wire.get("stages", ()):
        if isinstance(st, Mapping) and st.get("attempt_id"):
            stages_by_att.setdefault(str(st["attempt_id"]), []).append(st)

    eff_sort_by = sort_by
    anchor_info = comp.get("anchor") if isinstance(comp.get("anchor"), Mapping) else None
    if not eff_sort_by and anchor_info is not None:
        for c_info in (anchor_info.get("eval_contracts") or {}).values():
            if isinstance(c_info, Mapping) and isinstance(c_info.get("endpoint"), str) and c_info["endpoint"]:
                eff_sort_by = str(c_info["endpoint"])
                break
    if not eff_sort_by:
        for r_item in comp.get("rows", ()):
            if not isinstance(r_item, Mapping):
                continue
            for c_info in (r_item.get("eval_contracts") or {}).values():
                if isinstance(c_info, Mapping) and isinstance(c_info.get("endpoint"), str) and c_info["endpoint"]:
                    eff_sort_by = str(c_info["endpoint"])
                    break
            if eff_sort_by:
                break
    if not eff_sort_by:
        comp_metrics = comp.get("metrics") or []
        eff_sort_by = str(comp_metrics[0]) if comp_metrics else None

    metric_dirs = comp.get("metric_directions") if isinstance(comp.get("metric_directions"), Mapping) else {}
    eff_dir = direction or (str(metric_dirs.get(eff_sort_by, "max")) if eff_sort_by else "max")

    hidden_partial_valid = 0
    entries_raw: list[dict[str, Any]] = []
    for row in comp.get("rows", ()):
        if not isinstance(row, Mapping):
            continue
        validity = str(row.get("measurement_validity") or "NOT_MEASURED")
        if validity not in _VALID_MEASUREMENTS:
            continue
        state = str(row.get("state") or "UNKNOWN")
        is_clean_success = state in _SUCCESS_STATES
        is_partial = not is_clean_success
        if is_partial and not include_partial_valid and not row.get("is_anchor"):
            hidden_partial_valid += 1
            continue

        aid = str(row.get("attempt_id") or "")
        dedup_st: dict[str, Mapping[str, Any]] = {}
        st_order: list[str] = []
        for s_item in stages_by_att.get(aid, ()):
            sid_name = str(s_item.get("stage_id") or "")
            if not sid_name:
                continue
            if sid_name not in dedup_st:
                st_order.append(sid_name)
                dedup_st[sid_name] = s_item
            elif int(s_item.get("run_no", 1) or 1) >= int(dedup_st[sid_name].get("run_no", 1) or 1):
                dedup_st[sid_name] = s_item
        ordered_st = [dedup_st[k] for k in st_order]
        total_st = len(ordered_st)
        done_st = sum(1 for s in ordered_st if s.get("state") in _SUCCESS_STATES)
        fail_st = next(
            (s for s in ordered_st if s.get("state") in {"FAILED", "CRASHED", "TIMED_OUT", "CANCELLED"}),
            None,
        )
        failed_stage_id = str(fail_st.get("stage_id")) if fail_st is not None else None
        if fail_st is not None:
            dag_summary = f"{done_st}/{total_st} {failed_stage_id}:{fail_st.get('state')}"
        elif total_st > 0:
            dag_summary = f"{done_st}/{total_st} ok"
        else:
            dag_summary = state

        row_metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
        primary_cell = (
            row_metrics.get(eff_sort_by)
            if (eff_sort_by and isinstance(row_metrics.get(eff_sort_by), Mapping))
            else {}
        )
        primary_val = primary_cell.get("value") if _is_finite_number(primary_cell.get("value")) else None
        delta_val = (
            primary_cell.get("delta_vs_anchor")
            if _is_finite_number(primary_cell.get("delta_vs_anchor"))
            else None
        )

        ge = row.get("gate_evaluation") if isinstance(row.get("gate_evaluation"), Mapping) else None
        gate_summary: str | None = None
        if ge is not None:
            lb_tot = int(ge.get("layer_b_total") or 0)
            if lb_tot > 0:
                gate_summary = (
                    f"{ge.get('status', '—')} "
                    f"(A:{ge.get('layer_a_passed', 0)}/{ge.get('layer_a_total', 0)} "
                    f"B:{ge.get('layer_b_passed', 0)}/{lb_tot}; "
                    f"{ge.get('passed_count', 0)}P/{ge.get('failed_count', 0)}F/{ge.get('missing_count', 0)}M)"
                )
            else:
                gate_summary = (
                    f"{ge.get('status', '—')} "
                    f"({ge.get('passed_count', 0)}P/{ge.get('failed_count', 0)}F/{ge.get('missing_count', 0)}M)"
                )

        flat_metrics = {
            str(mk): mc.get("value")
            for mk, mc in row_metrics.items()
            if isinstance(mc, Mapping) and _is_finite_number(mc.get("value"))
        }
        entry: dict[str, Any] = {
            "study_id": row.get("study_id"),
            "attempt_id": aid,
            "arm_name": row.get("arm_name"),
            "state": state,
            "partial_valid": is_partial,
            "failed_stage": failed_stage_id,
            "dag_summary": dag_summary,
            "is_anchor": bool(row.get("is_anchor")),
            "eval_contract_id": row.get("eval_contract_id"),
            "measurement_validity": validity,
            "scientific_assessment": row.get("scientific_assessment", "PENDING"),
            "metric": eff_sort_by,
            "value": primary_val,
            "delta_vs_anchor": delta_val,
            "gate_status": ge.get("status") if ge is not None else None,
            "gate_summary": gate_summary,
            "layer_a_passed": ge.get("layer_a_passed") if ge is not None else None,
            "layer_a_total": ge.get("layer_a_total") if ge is not None else None,
            "layer_b_passed": ge.get("layer_b_passed") if ge is not None else None,
            "layer_b_total": ge.get("layer_b_total") if ge is not None else None,
            "metrics": flat_metrics,
        }
        if ge is not None:
            entry["gate_evaluation"] = ge
        entries_raw.append(entry)

    def _lb_sort_key(item: Mapping[str, Any]) -> tuple[int, float, str]:
        val = item.get("value")
        if not _is_finite_number(val):
            return (1, float("inf"), str(item.get("attempt_id") or ""))
        f_val = float(val)
        return (0, f_val if eff_dir == "min" else -f_val, str(item.get("attempt_id") or ""))

    entries_raw.sort(key=_lb_sort_key)
    max_items = max(1, int(limit))
    ranked = entries_raw[:max_items]
    for idx, item in enumerate(ranked, start=1):
        item["rank"] = idx

    return {
        "schema": "looplab.leaderboard/v1",
        "study_id": eff_study,
        "sort_by": eff_sort_by,
        "direction": eff_dir,
        "include_partial_valid": bool(include_partial_valid),
        "hidden_partial_valid_count": hidden_partial_valid,
        "anchor": comp.get("anchor"),
        "count": len(ranked),
        "total_matched": len(entries_raw),
        "entries": ranked,
        "comparability_warnings": comp.get("comparability_warnings", []),
    }


def format_leaderboard_table(payload: Mapping[str, Any]) -> str:
    """Render a compact ASCII leaderboard table for terminal inspection."""
    entries = [r for r in (payload.get("entries") or ()) if isinstance(r, Mapping)]
    if not entries:
        hidden = int(payload.get("hidden_partial_valid_count", 0) or 0)
        if hidden > 0:
            return (
                f"No clean SUCCEEDED valid attempts ({hidden} VALID_OBSERVED attempt(s) with failed optional/post "
                "stages hidden; pass --include-partial-valid to display them)."
            )
        return "No valid measured attempts in leaderboard."

    metric_col = str(payload.get("sort_by") or "VALUE")
    has_anchor = payload.get("anchor") is not None
    has_gate = any(r.get("gate_summary") for r in entries)
    headers = ["RANK", "STUDY", "ARM", "STATE", metric_col[:24]]
    if has_anchor:
        headers.append("DELTA")
    if has_gate:
        headers.append("GATES")
    headers.extend(["VERDICT", "DAG"])

    rows: list[list[str]] = []
    for item in entries:
        state_lbl = f"{item.get('state')}*" if item.get("partial_valid") else str(item.get("state") or "—")
        arm_lbl = str(item.get("arm_name") or item.get("attempt_id") or "—")
        if item.get("is_anchor"):
            arm_lbl = f"{arm_lbl} [anchor]"
        cells = [
            f"#{item.get('rank')}",
            str(item.get("study_id") or "—")[:20],
            arm_lbl[:30],
            state_lbl,
            _fmt_num(item.get("value")),
        ]
        if has_anchor:
            cells.append("ANCHOR" if item.get("is_anchor") else _fmt_num(item.get("delta_vs_anchor"), signed=True))
        if has_gate:
            cells.append(str(item.get("gate_summary") or "—"))
        cells.extend([
            str(item.get("scientific_assessment") or "PENDING"),
            str(item.get("dag_summary") or "—")[:28],
        ])
        rows.append(cells)

    widths = [len(h) for h in headers]
    for r_cells in rows:
        for idx, c_txt in enumerate(r_cells):
            if len(c_txt) > widths[idx]:
                widths[idx] = len(c_txt)
    lines = [
        "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)),
        "  ".join("-" * widths[i] for i in range(len(headers))),
    ]
    for r_cells in rows:
        lines.append("  ".join(c_txt.ljust(widths[i]) for i, c_txt in enumerate(r_cells)))
    hidden = int(payload.get("hidden_partial_valid_count", 0) or 0)
    if hidden > 0:
        lines.append(
            f"Note: {hidden} additional VALID_OBSERVED attempt(s) with failed post-stages hidden "
            "(pass --include-partial-valid to include)."
        )
    return "\n".join(lines)


def format_leaderboard_markdown(payload: Mapping[str, Any]) -> str:
    """Render a GitHub-flavored Markdown leaderboard table."""
    entries = [r for r in (payload.get("entries") or ()) if isinstance(r, Mapping)]
    if not entries:
        return "_No valid measured attempts in leaderboard._"
    metric_col = str(payload.get("sort_by") or "Value")
    has_anchor = payload.get("anchor") is not None
    has_gate = any(r.get("gate_summary") for r in entries)
    headers = ["Rank", "Study", "Arm", "State", f"`{metric_col}`"]
    if has_anchor:
        headers.append("Delta vs Anchor")
    if has_gate:
        headers.append("Gates")
    headers.extend(["Verdict", "DAG"])
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for item in entries:
        state_lbl = f"`{item.get('state')}*`" if item.get("partial_valid") else f"`{item.get('state')}`"
        arm_lbl = f"**{item.get('arm_name')}** *(anchor)*" if item.get("is_anchor") else f"`{item.get('arm_name')}`"
        cells = [
            str(item.get("rank")),
            f"`{item.get('study_id')}`",
            arm_lbl,
            state_lbl,
            _fmt_num(item.get("value")),
        ]
        if has_anchor:
            cells.append("`ANCHOR`" if item.get("is_anchor") else _fmt_num(item.get("delta_vs_anchor"), signed=True))
        if has_gate:
            cells.append(str(item.get("gate_summary") or "—"))
        cells.extend([
            f"`{item.get('scientific_assessment', 'PENDING')}`",
            f"`{item.get('dag_summary', '—')}`",
        ])
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


__all__ = [
    "build_leaderboard",
    "compare_attempts",
    "format_comparison_gate_matrix",
    "format_comparison_markdown",
    "format_comparison_table",
    "format_leaderboard_markdown",
    "format_leaderboard_table",
    "resolve_cross_study_attempt",
]
