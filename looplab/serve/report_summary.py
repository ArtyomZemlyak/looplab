"""Deterministic report cards over recorded evidence and separately attributed prose."""
from __future__ import annotations

from itertools import islice
from urllib.parse import quote

from looplab.core.display_prose import project_prose_fields
from looplab.core.fitness import finite_metric, format_metric
from looplab.engine.champion_caveats import champion_metric_caveats
from looplab.events.invalidation import node_evidence
from looplab.events.replay import flagged_node_ids, fold
from looplab.serve.node_comparison import completion_parents, completion_score_comparison

MAX_METRICS = 4
REPORT_PROSE = (
    "headline", "summary", "verdict", "champion_summary", "body_markdown", "caveats",
    "what_worked", "what_didnt", "learnings", "next_directions", "recommendation",
    "recommendation_limits",
)
SUMMARY_PROSE = ("headline", "summary", "caveats", "next_directions", "recommendation",
                 "recommendation_limits")

BASIS_LABELS = {
    "recorded_values": "Recorded values",
    "declared_baseline": "Declared baseline",
    "same_parent_conditions": "Parent with matching recorded conditions",
    "paired_control": "Paired contrast with control",
}
LIMIT_LABELS = {
    "recorded_values_only": "Recorded values alone do not establish comparable improvement.",
    "declared_baseline": "A declared baseline gives a numeric difference. Matching conditions and statistical significance require separate evidence.",
    "paired_comparability_unverified": "Scientific comparability has yet to be verified for some displayed contrasts.",
    "missing_metrics": "Some requested measurements are unavailable.",
    "withdrawn_evidence": "Evidence was withdrawn. Affected measurements have been withheld.",
    "salvaged": "The objective was recovered after an evaluation failure.",
    "trust_flagged": "A trust check flagged the selected result.",
    "params_overridden": "The executed parameters differ from the experiment record.",
    "mixed_comparability": "Evaluation conditions differ within this run.",
    "merged_coordinates": "The selected result combines coordinates from multiple parents.",
    "retargeted_objective": "The run objective changed.",
    "stale_artifact": "The selected result depends on an older artifact attempt.",
}
FRESHNESS_REASONS = {
    "newer_terminal": "A newer evaluation result is available.",
    "newer_operator_direction": "The operator gave a newer direction.",
    "newer_nodes": "The run contains newer experiments.",
    "superseded_report": "A newer report version is available.",
    "report_not_current": "This version is outside the current report.",
    "attempt_changed": "A referenced attempt has changed.",
    "measurement_changed": "A referenced measurement has changed.",
    "incomplete_evidence": "Report evidence is incomplete.",
    "newer_campaign_evidence": "Campaign evidence changed after publication.",
    "coverage_inconsistent": "The report claims more experiments than are visible.",
}


def has_run_summary(report) -> bool:
    return bool(report and (report.get("trigger") == "external" or report.get("campaign_overview")
                            or (report.get("publisher") or {}).get("kind") == "external_agent"))


def report_display(report: dict) -> dict:
    display = project_prose_fields(report, REPORT_PROSE)
    if report.get("campaign_overview"):
        display["campaign_overview"] = project_prose_fields(report["campaign_overview"], REPORT_PROSE)
    return display


def _recorded_node(state, node_id, attempt=None):
    node = state.nodes.get(node_id)
    if (node is not None and node.status == "evaluated" and not node.tombstoned
            and node_id not in state.aborted_nodes and (attempt is None or node.attempt == attempt)):
        return node
    return None


def _value(node, key, objective_key):
    if node is None:
        return None
    if key == "objective":
        return finite_metric((node.extra_metrics or {}).get(objective_key) if objective_key else node.metric)
    if key == "metric":
        return finite_metric((node.extra_metrics or {}).get(key, node.metric))
    value = (node.extra_metrics or {}).get(key)
    return finite_metric(value)


def _run_metrics(report, published, current):
    refs = report.get("key_metrics") or {}
    nodes = refs.get("nodes") or []
    baseline_id = refs.get("baseline_node_id")
    selected = published.best()
    target_ref = next((ref for ref in nodes if selected and ref["node_id"] == selected.id
                       and ref["node_id"] != baseline_id), None)
    if target_ref is None:
        target_ref = next((ref for ref in nodes if ref["node_id"] != baseline_id), None)
    if target_ref is None and selected is not None:
        target_ref = {"node_id": selected.id, "node_generation": selected.attempt}
    target = (_recorded_node(published, target_ref["node_id"], target_ref.get("node_generation"))
              if target_ref else None)
    baseline_ref = next((ref for ref in nodes if ref["node_id"] == baseline_id), {})
    baseline = _recorded_node(published, baseline_id, baseline_ref.get("node_generation"))
    basis = "declared_baseline" if baseline_id is not None else "recorded_values"
    if baseline_id is None and target is not None:
        parents = completion_parents(target, published)
        comparison = completion_score_comparison(
            target, parents, published, set(flagged_node_ids(published)))
        if comparison["status"] == "same":
            baseline_id = parents[0]["node_id"]
            baseline = published.nodes[baseline_id]
            basis = "same_parent_conditions"
    withdrawn = current.invalidated_evidence
    target_withdrawn = target is not None and node_evidence(target.id, target.attempt) in withdrawn
    baseline_withdrawn = baseline is not None and node_evidence(baseline.id, baseline.attempt) in withdrawn
    report_withdrawn = f"report:{report.get('published_seq')}" in withdrawn
    metrics = refs.get("metrics") or (
        [{"key": "objective", "label": "", "role": "primary"},
         *({"key": key, "label": ""} for key in sorted(target.extra_metrics or {})
           if key not in {"metric", "objective", published.objective_key})] if target else [])
    rows = []
    seen = set()
    for metric in sorted(metrics, key=lambda row: row.get("role") != "primary"):
        key = metric["key"]
        if key in seen:
            continue
        seen.add(key)
        value = None if target_withdrawn or report_withdrawn else _value(target, key, published.objective_key)
        # A recorded same-parent check applies to the task's primary evaluation score only.
        plain_metric = key == "metric" and all(
            "metric" not in (node.extra_metrics or {}) for node in (target, baseline) if node)
        compare = target is not None and target.id != baseline_id and (
            basis == "declared_baseline" or (basis == "same_parent_conditions" and (key == "objective" or plain_metric)))
        base = (_value(baseline, key, published.objective_key)
                if compare and not baseline_withdrawn and not report_withdrawn else None)
        rows.append({
            "key": key, "label": metric["label"] or (published.objective_key if key == "objective" else "") or "",
            "value": value,
            "node_id": target_ref["node_id"] if target_ref else None,
            "attempt": target.attempt if target is not None else None,
            "baseline_node_id": baseline_id if compare else None,
            "baseline_attempt": baseline.attempt if compare and baseline is not None else None,
            "baseline_value": base, "delta": finite_metric(value - base) if value is not None and base is not None else None,
            "basis": basis if compare or basis == "declared_baseline" else "recorded_values",
            **{field: metric[field] for field in ("test_id", "cohort", "policy") if field in metric},
        })
        if len(rows) == MAX_METRICS:
            break
    return rows, target, baseline, report_withdrawn or target_withdrawn or baseline_withdrawn


def run_summary(events, state, report, run_id: str, *, overview: bool = False,
                source_complete: bool = True) -> dict | None:
    if not has_run_summary(report):
        return None
    seq = report.get("published_seq")
    if type(seq) is not int:
        return None
    # Freeze all measurements at publication. Retrying a node or refreshing a metric must not
    # silently rewrite an older report. Current evidence withdrawals still apply.
    published = state if events and events[-1].seq == seq else fold(e for e in events if e.seq < seq)
    metrics, target, baseline, withdrawn = _run_metrics(report, published, state)
    from looplab.harness.overview import overview_freshness

    prose = project_prose_fields(report["campaign_overview"] if overview else report, SUMMARY_PROSE)
    freshness = overview_freshness(events, seq, report.get("at_node"), len(state.nodes))
    reasons = freshness["reasons"]
    current_seq = (state.report or {}).get("published_seq")
    if not overview and current_seq != seq:
        reasons.append({"code": "superseded_report" if current_seq is not None and current_seq > seq
                        else "report_not_current"})
    if withdrawn:
        reasons.append({"code": "withdrawn_evidence"})
    if type(report.get("at_node")) is int and report["at_node"] > len(state.nodes):
        reasons.append({"code": "coverage_inconsistent"})
    observed = [(_recorded_node(state, node.id, node.attempt), node)
                for node in (target, baseline) if node is not None]
    if any(after is None for after, before in observed):
        reasons.append({"code": "attempt_changed"})
    elif any(after.metric != before.metric or after.extra_metrics != before.extra_metrics
             for after, before in observed):
        reasons.append({"code": "measurement_changed"})
    if reasons:
        freshness["status"] = "stale"
    if not source_complete:
        reasons.append({"code": "incomplete_evidence"})
        if freshness["status"] == "current":
            freshness["status"] = "unknown"
    freshness.update(published_seq=seq, at_node=report.get("at_node"), current_nodes=len(state.nodes),
                     run_status="finished" if state.finished else "running")
    bases = {metric["basis"] for metric in metrics}
    codes = [code for basis, code in (("declared_baseline", "declared_baseline"),
                                      ("recorded_values", "recorded_values_only")) if basis in bases]
    if any(m["value"] is None for m in metrics):
        codes.append("missing_metrics")
    if withdrawn:
        codes.append("withdrawn_evidence")
    if target and published.best() is target:
        codes.extend(champion_metric_caveats(published))
    flagged = set(flagged_node_ids(published))
    for node in (target, baseline):
        if node is None:
            continue
        if (node.metric_provenance or {}).get("salvaged") and "salvaged" not in codes:
            codes.append("salvaged")
        if node.id in flagged and "trust_flagged" not in codes:
            codes.append("trust_flagged")
    root = f"/api/runs/{quote(run_id, safe='')}"
    artifacts = [{"kind": "figure", "label": figure.get("caption") or "",
                  "href": f"{root}/report-figures/{figure['figure_id']}"}
                 for figure in report.get("figures") or []]
    raw = prose.get("raw_text")
    return {
        "headline": (prose.get("summary", "").split("\n", 1)[0][:800] if overview
                     else prose.get("headline") or prose.get("summary", "").split("\n", 1)[0][:800]),
        "metrics": metrics,
        "limitations": [item for item in [prose.get("recommendation_limits"), *prose["caveats"]] if item][:4],
        "limitation_codes": codes, "artifacts": artifacts,
        "next_steps": [item for item in [prose.get("recommendation"), *prose["next_directions"]] if item][:4],
        "freshness": freshness, "stale": freshness["status"] == "stale",
        **({"raw_text": raw, "display_normalized": True} if raw else {}),
    }


def _paired_contrasts(runs):
    for run in runs:
        for experiment in run["experiments"]:
            for contrast in experiment["contrasts"]:
                origin = contrast.get("treatment_source") or {}
                control = contrast.get("control_source") or {}
                if contrast.get("status") == "computed" and not (origin.get("stale") or control.get("stale")):
                    yield run, experiment, contrast, origin, control


def campaign_summary(narrative, runs, *, evidence_changed: bool, sources_complete: bool) -> dict:
    """Keep live paired estimates distinct from the versioned campaign interpretation."""
    narrative = narrative or {}
    metrics, artifacts = [], []
    for run, experiment, contrast, origin, control in islice(_paired_contrasts(runs), MAX_METRICS):
        science = (contrast.get("scientific_comparability") or {}).get("status", "unknown")
        metrics.append({
            "key": contrast["metric"], "label": "", "basis": "paired_control",
            "value": finite_metric(contrast.get("treatment_value")),
            "baseline_value": finite_metric(contrast.get("control_value")),
            "delta": finite_metric(contrast.get("delta")),
            "ci95_low": finite_metric(contrast.get("ci95_low")),
            "ci95_high": finite_metric(contrast.get("ci95_high")),
            "node_id": origin.get("node_id"), "attempt": origin.get("node_generation"),
            "run_id": origin.get("run_id"), "baseline_node_id": control.get("node_id"),
            "baseline_attempt": control.get("node_generation"), "baseline_run_id": control.get("run_id"),
            "test_id": contrast.get("test_id"), "scientific_comparability": science,
        })
        root = f"/api/runs/{quote(run['run_id'], safe='')}"
        exp_id = quote(experiment["experiment_id"], safe="")
        artifact = {"kind": "comparison", "label": experiment["title"] or experiment["experiment_id"],
                    "href": f"{root}/experiments/{exp_id}/comparison"}
        if artifact not in artifacts:
            artifacts.append(artifact)
    status = "stale" if evidence_changed else "current" if sources_complete and narrative else "unknown"
    limitations = narrative.get("limitations") or []
    steps = narrative.get("next_steps") or []
    raw = {key: value for key, value in (narrative.get("raw_text") or {}).items() if key != "body_markdown"}
    return {
        "headline": narrative.get("title") or next(iter(narrative.get("key_findings") or []), ""),
        "metrics": metrics, "limitations": limitations[:4], "next_steps": steps[:4],
        "limitation_codes": (["paired_comparability_unverified"]
                             if any(m["scientific_comparability"] != "attested" for m in metrics) else []),
        "artifacts": artifacts, "stale": status == "stale",
        "freshness": {"status": status, "published_revision": narrative.get("revision"),
                      "reasons": [{"code": "newer_campaign_evidence"}] if evidence_changed else []},
        **({"raw_text": raw, "display_normalized": True} if raw else {}),
    }


def summary_markdown(card: dict) -> list[str]:
    """Render a card as readable Markdown without embedding its JSON shape."""
    fmt = lambda value: format_metric(value, absent="not measured", precision=8)
    lines = ["", "### Report summary", f"Freshness: **{card['freshness']['status']}**"]
    freshness = card["freshness"]
    if freshness.get("at_node") is not None:
        lines += [f"Coverage: {freshness['at_node']} of {freshness['current_nodes']} nodes"]
    if freshness.get("run_status"):
        lines += [f"Run: {freshness['run_status']}"]
    lines += [FRESHNESS_REASONS[reason["code"]] for reason in freshness["reasons"]
              if reason["code"] in FRESHNESS_REASONS]
    if card["metrics"]:
        lines += ["", "**Recorded measurements**"]
        for row in card["metrics"]:
            value = f"{row.get('label') or row['key']} = {fmt(row['value'])}"
            if row.get("node_id") is not None:
                node = f"{row.get('run_id') or ''}#{row['node_id']}"
                value += f" ({node}, attempt {row['attempt'] if row['attempt'] is not None else 'unknown'})"
            baseline = (f" {row.get('baseline_run_id') or ''}#{row['baseline_node_id']}"
                        if row.get("baseline_node_id") is not None else "")
            basis = BASIS_LABELS[row["basis"]]
            for name, field in (("test", "test_id"), ("cohort", "cohort"), ("policy", "policy")):
                if row.get(field):
                    basis += f" · {name} {row[field]}"
            line = f"- {value} · {basis}"
            if baseline:
                if row.get("baseline_attempt") is not None:
                    baseline += f" (attempt {row['baseline_attempt']})"
                line += f" · control{baseline} = {fmt(row['baseline_value'])}"
                if row['delta'] is not None:
                    line += f" · Δ {fmt(row['delta'])}"
            if row.get("ci95_low") is not None and row.get("ci95_high") is not None:
                line += f" · 95% CI [{fmt(row['ci95_low'])}, {fmt(row['ci95_high'])}]"
            lines.append(line)
    if card["headline"]:
        lines += ["", "**Author’s interpretation**", card["headline"]]
    for label, items in (
        ("Limitations", [*(LIMIT_LABELS.get(code, code) for code in card["limitation_codes"]), *card["limitations"]]),
        ("Artifacts", [f"[{artifact['kind']}]({artifact['href']}) {artifact['label']}".strip()
                       for artifact in card["artifacts"]]),
        ("Next steps from the author", card["next_steps"]),
    ):
        if items:
            lines += ["", f"**{label}**", *(f"- {item}" for item in items)]
    if card.get("display_normalized"):
        lines += ["", "Display spacing corrected."]
    return lines
