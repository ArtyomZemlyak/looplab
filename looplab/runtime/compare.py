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


def format_comparison_table(report: Mapping[str, Any]) -> str:
    """Render an aligned human-readable ASCII comparison table (preserving '—' for null metrics)."""
    metric_names = [str(m) for m in (report.get("metrics") or ())]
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
    if warns:
        lines.append("")
        for w in warns:
            lines.append(f"WARNING: {w}")
    return "\n".join(lines)


def format_comparison_markdown(report: Mapping[str, Any]) -> str:
    """Render a GitHub-flavored Markdown comparison table (preserving '—' for null metrics)."""
    metric_names = [str(m) for m in (report.get("metrics") or ())]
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
    if warns:
        lines.append("")
        for w in warns:
            lines.append(f"> **Comparability Warning:** {w}")
    return "\n".join(lines)


__all__ = [
    "compare_attempts",
    "format_comparison_markdown",
    "format_comparison_table",
    "resolve_cross_study_attempt",
]
