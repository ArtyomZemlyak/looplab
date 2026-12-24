"""Experiment ancestry and strategy projections derived from authority facts."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping
from contextlib import suppress
from graphlib import CycleError, TopologicalSorter
from html import escape
from math import isfinite
import re
from types import SimpleNamespace

from looplab.core.policy import build_strategy_candidate, evaluate_strategy
from looplab.packs.upstream.promotion import current_base
from looplab.protocol import dto as d

DEFECT_STAGES = ("train_data", "infer_input", "metric_code", "gate_rule", "report")
EDGE_TYPES = ("derived_from", "stack", "compared_to", "uses_artifact", "produces")
ACTIONS = {
    "train_data": "RETRAIN_REQUIRED",
    "infer_input": "RECOMPUTE_PREDICTIONS",
    "metric_code": "RECOMPUTE_METRICS_ONLY",
    "gate_rule": "RECOMPUTE_GATE_ONLY",
    "report": "REPORT_ONLY",
}
_VALID = {"VALID_OBSERVED", "VALID_PROTECTED"}
_REPORTED = _VALID | {"UNVERIFIED_SELF_REPORTED"}
_SUCCESS = {"SUCCEEDED", "REUSED"}


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _digest(value: object) -> str | None:
    if isinstance(value, Mapping):
        value = value.get("sha256")
    if not isinstance(value, str):
        return None
    for prefix in ("artifact:", "sha256:", "external:"):
        value = value.removeprefix(prefix)
    value = value.lower()
    return value if re.fullmatch("[0-9a-f]{64}", value) else None


def _measured(row: Mapping) -> bool:
    return row.get("state") in _SUCCESS and row.get("measurement_validity") in _VALID


def _comparable(row: Mapping) -> bool:
    return row.get("state") in _SUCCESS and row.get("measurement_validity") in _REPORTED


def _number(value: object) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def _anchor(data: Mapping, study_id: str) -> object:
    # current_base consumes only fact_refs and the attempt identity/source fields.
    rows = tuple(SimpleNamespace(
        attempt_id=row["attempt_id"], study_id=row["study_id"], source_digest=row.get("source_digest", ""),
    ) for row in data.get("attempts", ()))
    snapshot = SimpleNamespace(fact_refs=tuple(data.get("fact_refs", ())), attempts=rows)
    return current_base(snapshot, study_id)


def _parents(row: Mapping, card: Mapping) -> list[str]:
    dependencies = _mapping(card.get("depends_on"))
    values = list(row.get("parent_attempt_ids", ()))
    if row.get("parent_attempt_id"):
        values.append(row["parent_attempt_id"])
    if not values:
        values.extend(dependencies.get("parent_attempt_ids", ()))
        if dependencies.get("parent_attempt_id"):
            values.append(dependencies["parent_attempt_id"])
    return list(dict.fromkeys(values))


def _summary(
    strategy: Mapping, anchor: str | None, nodes: dict, attempts: Mapping, experiments: Mapping,
    study_id: str, eval_contracts: tuple | list = (),
) -> dict:
    fast = strategy.get("fast_contract_id")
    if not fast and eval_contracts:
        exploratory = [
            row.get("eval_contract_id") for row in eval_contracts
            if isinstance(row, Mapping)
            and row.get("inferential_tier", "EXPLORATORY") == "EXPLORATORY"
            and not row.get("protected_release_digest")
            and row.get("eval_contract_id")
        ]
        if len(exploratory) == 1:
            fast = exploratory[0]
    spokes = []
    wins = []
    used = {
        parent for row in nodes.values()
        if row.get("study_id") == study_id and len(row.get("parent_attempt_ids", ())) > 1
        for parent in row["parent_attempt_ids"]
    }
    designs: set[tuple[str, str | None]] = set()
    candidates: list[dict[str, object]] = []
    for identity, node in sorted(nodes.items()):
        if node.get("kind") != "attempt" or node.get("study_id") != study_id:
            continue
        attempt = attempts[identity]
        if attempt.get("attempt_kind") == "eval":
            continue
        candidates.append(build_strategy_candidate(
            attempt_id=identity,
            eval_contract_id=node.get("eval_contract_id"),
            endpoint=node.get("endpoint"),
            direction=str(node.get("direction", "max")),
            measurement_validity=str(node.get("measurement_validity", "NOT_MEASURED")),
            metrics=node.get("metrics", {}),
            metric_value=node.get("metric_value"),
            metric_delta=node.get("metric_delta"),
            verdict=str(node.get("verdict", "PENDING")),
            implementation_assessment=str(node.get("implementation_assessment", "NOT_CHECKED")),
            state=str(node.get("state", "")),
            role=str(node.get("role", "")),
            gpu_hours=float(node.get("gpu_hours", 0.0) or 0.0),
        ))
        if anchor:
            if node.get("parent_attempt_ids") != [anchor]:
                continue
            if not fast or node.get("eval_contract_id") != fast:
                continue
            spokes.append(identity)
        elif fast and node.get("eval_contract_id") != fast:
            continue
        design = experiments.get(attempt.get("experiment_id"), {})
        fingerprint = str(design.get("fingerprint") or design.get("experiment_id") or identity)
        win_key = (fingerprint, node.get("eval_contract_id"))
        node_measured = node.get("state") in _SUCCESS and node.get("measurement_validity") in _VALID
        has_evidence = bool(attempt.get("evidence_refs") or node.get("verified_eval_attempt_id"))
        if (node.get("verdict") == "GO" and node.get("implementation_assessment") == "CLEAN"
                and node_measured and has_evidence and not node.get("review")
                and identity not in used and win_key not in designs):
            wins.append(identity)
            designs.add(win_key)
    threshold = strategy["min_clean_wins_to_stack"]
    evaluation = evaluate_strategy(
        strategy, candidates, clean_wins_count=len(wins), fanout=len(spokes),
    )
    ready = bool(evaluation["ready_for_stack"])
    return {
        "study_id": study_id,
        "mode": strategy["mode"],
        "execution_mode": strategy.get("execution_mode", "advisory"),
        "anchor_attempt_id": anchor,
        "fast_contract_id": fast,
        "full_contract_id": strategy.get("full_contract_id"),
        "target_fanout": strategy["target_fanout"],
        "fanout": len(spokes),
        "spokes": spokes,
        "clean_wins": wins,
        "clean_wins_since_anchor": len(wins),
        "min_clean_wins_to_stack": threshold,
        "threshold_reached": len(wins) >= threshold,
        "ready_for_stack": ready,
        "promoted": evaluation["promoted"],
        "killed": evaluation["killed"],
        "pareto_frontier": evaluation["pareto_frontier"],
        "transitions": evaluation["transitions"],
        "recommendations": evaluation["recommendations"],
        "policy_evaluation": evaluation,
        "advisory": strategy.get("execution_mode", "advisory") == "advisory",
        "skill_id": strategy.get("skill_id"),
        "selection_notes": strategy.get("selection_notes", ""),
        "strategy": strategy,
    }


def project_lineage(
    snapshot: object, lessons: tuple = (), knowledge_edges: tuple = (), *,
    study_id: str | None = None, domain: str | None = None,
) -> dict[str, object]:
    """Project authority assessments without depending on an asynchronous knowledge store."""
    del lessons, knowledge_edges
    data = d.to_wire(snapshot)
    studies = {
        row["study_id"]: row for row in data.get("studies", ())
        if (study_id is None or row["study_id"] == study_id)
        and (domain is None or row.get("domain_id") == domain)
    }
    attempt_order = {
        row["attempt_id"]: index for index, row in enumerate(data.get("attempts", ()))
        if row.get("study_id") in studies
    }
    attempts = {
        row["attempt_id"]: row for row in data.get("attempts", ())
        if row.get("study_id") in studies
    }
    stage_metrics_by_attempt: dict[str, dict[str, dict]] = defaultdict(dict)
    for stage in sorted(data.get("stages", ()), key=lambda item: (item.get("run_no", 1), item.get("stage_id", ""))):
        target_attempt = stage.get("attempt_id")
        stage_metrics = _mapping(stage.get("metrics"))
        if target_attempt in attempts and stage_metrics:
            stage_metrics_by_attempt[target_attempt][stage["stage_id"]] = dict(stage_metrics)
    experiments = {
        row["experiment_id"]: row for row in data.get("experiments", ())
        if row.get("study_id") in studies
    }
    cards = {row["card_id"]: row for row in data.get("cards", ())}
    revisions = {
        (row["study_id"], row["protocol_rev"]): row for row in data.get("revisions", ())
    }
    anchors = {key: _anchor(data, key) for key in studies}
    strategies = {
        key: d.experiment_strategy_defaults(
            revisions.get((key, row.get("protocol_rev", 1)), {}).get("experiment_strategy", {}),
        )
        for key, row in studies.items()
    }
    for key, strategy in strategies.items():
        # A planning reference never changes the verified source base in upstream.
        if identity := strategy.get("anchor_attempt_id"):
            anchors[key] = SimpleNamespace(attempt_id=identity, protocol_rev=studies[key]["protocol_rev"])
    verified_eval_for_parent: dict[str, Mapping] = {}
    for row in sorted(attempts.values(), key=lambda item: (item.get("attempt_no", 1), item["attempt_id"])):
        if row.get("attempt_kind") == "eval" and _measured(row):
            parent_id = row.get("parent_attempt_id")
            if parent_id in attempts:
                parent_exp = experiments.get(attempts[parent_id].get("experiment_id"), {})
                eval_exp = experiments.get(row.get("experiment_id"), {})
                if parent_exp.get("eval_contract") == eval_exp.get("eval_contract"):
                    verified_eval_for_parent[parent_id] = row

    def effective_measurement(row: Mapping) -> tuple[str, dict, str | None]:
        validity = str(row.get("measurement_validity", "NOT_MEASURED"))
        metrics = dict(_mapping(row.get("metrics")))
        if row.get("attempt_kind") != "eval" and not _measured(row):
            child = verified_eval_for_parent.get(row["attempt_id"])
            if child is not None:
                merged = {**metrics, **dict(_mapping(child.get("metrics")))}
                return str(child.get("measurement_validity", validity)), merged, str(child["attempt_id"])
        return validity, metrics, None

    controls = {}
    for row in sorted(attempts.values(), key=lambda item: (item.get("attempt_no", 1), item["attempt_id"])):
        eff_val, eff_metrics, _ = effective_measurement(row)
        if row.get("state") in _SUCCESS and eff_val in _REPORTED:
            controls[(row["study_id"], row["experiment_id"], eff_val)] = {
                **row, "measurement_validity": eff_val, "metrics": eff_metrics,
            }
    nodes = {}
    edges = set()

    def edge(origin: str, target: str, kind: str) -> None:
        if origin != target:
            edges.add((origin, target, kind))

    def artifact(value: object) -> str | None:
        digest = _digest(value)
        if digest is None:
            return None
        identity = "artifact:" + digest
        if identity in attempts:
            raise ValueError("Attempt identity collides with an artifact identity")
        nodes.setdefault(identity, {"id": identity, "kind": "artifact", "label": digest[:12]})
        return identity

    for identity, row in sorted(attempts.items()):
        study = row["study_id"]
        design = experiments.get(row["experiment_id"], {})
        contract = _mapping(design.get("eval_contract"))
        card = cards.get(design.get("card_id"), {})
        parents = _parents(row, card)
        eff_validity, row_metrics, verified_eval_id = effective_measurement(row)
        eff_comparable = row.get("state") in _SUCCESS and eff_validity in _REPORTED
        eff_measured = row.get("state") in _SUCCESS and eff_validity in _VALID
        unresolved = [
            parent for parent in parents
            if parent not in attempts or attempts[parent].get("study_id") != study or parent == identity
        ]
        for parent in parents:
            if parent not in unresolved:
                edge(parent, identity, "stack" if len(parents) > 1 else "derived_from")
        baseline = controls.get((study, design.get("control_exp_id"), eff_validity))
        if baseline is None and design.get("control_exp_id") and not eff_comparable:
            possible = [
                candidate for (sid, eid, _), candidate in controls.items()
                if sid == study and eid == design["control_exp_id"]
            ]
            if possible:
                baseline = max(possible, key=lambda item: (item.get("attempt_no", 1), item["attempt_id"]))
        delta = None
        raw_delta = None
        control_id = None
        if baseline is not None and baseline["attempt_id"] != identity:
            baseline_design = experiments.get(baseline["experiment_id"], {})
            if baseline_design.get("eval_contract") == contract:
                control_id = baseline["attempt_id"]
                edge(control_id, identity, "compared_to")
                endpoint = contract.get("endpoint")
                a = row_metrics.get(endpoint)
                b = _mapping(baseline.get("metrics")).get(endpoint)
                if (eff_comparable and eff_validity == baseline.get("measurement_validity")
                        and _number(a) and _number(b)):
                    with suppress(OverflowError):
                        value = a - b
                        if _number(value):
                            raw_delta = value
                            delta = -value if contract.get("direction") == "min" else value
        raw_verdict = row.get("scientific_assessment", "PENDING")
        verdict = (
            "PIVOT"
            if raw_verdict == "INCONCLUSIVE" and _mapping(row.get("plan")).get("tactical_decision") == "PIVOT"
            else raw_verdict
        )
        implementation = row.get("implementation_assessment", "NOT_CHECKED")
        tier = contract.get("inferential_tier", row.get("inferential_tier", "EXPLORATORY"))
        evidenced = eff_measured if tier != "EXPLORATORY" else row.get("state") in _SUCCESS
        conflict = raw_verdict in {"GO", "KILL"} and (
            implementation != "CLEAN" or not evidenced or not (row.get("evidence_refs") or verified_eval_id)
        )
        if conflict:
            verdict = "REVIEW_REQUIRED"
        anchor = anchors[study]
        is_anchor = anchor is not None and anchor.attempt_id == identity
        review = bool(unresolved or conflict or design.get("control_exp_id") and not control_id)
        role = "anchor" if is_anchor else (
            "stack" if len(parents) > 1 else "spoke" if parents else "standalone"
        )
        endpoint_name = contract.get("endpoint")
        primary_metric = row_metrics.get(endpoint_name) if endpoint_name else None
        nodes[identity] = {
            "id": identity, "kind": "attempt", "label": design.get("arm_name") or identity,
            "study_id": study, "state": row.get("state"), "role": role,
            "attempt_no": row.get("attempt_no", 1),
            "order_index": attempt_order.get(identity, 0),
            "measurement_validity": eff_validity,
            "verified_eval_attempt_id": verified_eval_id,
            "plan": row.get("plan", {}), "priority": row.get("plan", {}).get("priority", 0),
            "plan_status": "PARKED" if row.get("plan", {}).get("parked") and row.get("state") == "READY"
            else row.get("state"),
            "git_head_sha": _mapping(row.get("git_provenance")).get("git_head_sha"),
            "git_dirty": _mapping(row.get("git_provenance")).get("git_dirty"),
            "runtime_gate": row.get("runtime_gate", {}),
            "fidelity": row.get("runtime_gate", {}).get("status", "UNBOUND"),
            "launch_overrides": row.get("launch_overrides", {}), "protocol_rev": row.get("protocol_rev"),
            "is_anchor": is_anchor, "anchor_rev": anchor.protocol_rev if is_anchor else None,
            "hypothesis_id": card.get("hypothesis_id"), "parent_attempt_ids": parents,
            "control_attempt_id": control_id, "verdict": verdict,
            "scientific_assessment": raw_verdict,
            "implementation_assessment": implementation,
            "endpoint": endpoint_name,
            "metric_value": primary_metric if _number(primary_metric) else None,
            "metrics": row_metrics,
            "metrics_by_stage": stage_metrics_by_attempt.get(identity, {}),
            "metric_delta": delta, "raw_metric_delta": raw_delta,
            "direction": contract.get("direction", "max"),
            "eval_contract_id": contract.get("eval_contract_id"),
            "inferential_tier": contract.get("inferential_tier", row.get("inferential_tier")),
            "gpu_hours": row.get("device_hours_spent", 0),
            "review": "REVIEW_REQUIRED" if review else None,
            "legacy": bool(unresolved),
        }
        for reference in row.get("artifact_refs", ()):
            if key := artifact(reference):
                edge(identity, key, "produces")
        if key := artifact(row.get("source_ref")):
            edge(key, identity, "uses_artifact")

    for stage in data.get("stages", ()):
        target = stage.get("attempt_id")
        if target not in attempts:
            continue
        for value in _mapping(_mapping(stage.get("spec")).get("inputs")).values():
            if key := artifact(value):
                edge(key, target, "uses_artifact")
        origin = stage.get("reused_from_attempt")
        if origin in attempts and attempts[origin]["study_id"] == attempts[target]["study_id"]:
            edge(origin, target, "derived_from")
        if key := artifact(stage.get("checkpoint_ref")):
            edge(target, key, "produces")
        external = _mapping(stage.get("external_checkpoint"))
        if key := artifact(external.get("external_pin")):
            nodes[key]["external"] = True
            nodes[key]["checkpoint_step"] = external.get("step")
            edge(target, key, "produces")

    summaries = {}
    for key in sorted(studies):
        anchor = anchors[key]
        rev = studies[key].get("protocol_rev", 1)
        active = revisions.get((key, rev), {})
        summary = _summary(
            strategies[key], anchor.attempt_id if anchor else None, nodes, attempts, experiments, key,
            eval_contracts=active.get("eval_contracts", ()),
        )
        summary.update(
            protocol_rev=rev, reason=active.get("reason", ""), runtime_gate=active.get("runtime_gate", {}),
            anchor_source="strategy" if strategies[key].get("anchor_attempt_id") else "managed_base",
            planned_cards=[
                {"id": card["card_id"], **card["plan"],
                 "status": "PARKED" if card["plan"].get("parked") else card["state"]}
                for card in cards.values() if card.get("study_id") == key and card.get("plan")
            ],
            revisions=[{"revision": number, "reason": row.get("reason", "")}
                       for (sid, number), row in sorted(revisions.items()) if sid == key],
        )
        summaries[key] = summary
        for identity in summary["clean_wins"]:
            nodes[identity]["ready_to_stack"] = True
    single = next(iter(summaries.values())) if len(summaries) == 1 else None
    return {
        "nodes": [nodes[key] for key in sorted(nodes)],
        "edges": [{"from": a, "to": b, "type": kind} for a, b, kind in sorted(edges)],
        "strategy_summary": single,
        "strategy_summaries": summaries,
        "projection_source": "authority",
    }


def compute_blast_radius(
    affected_by: str, defect_stage: str, graph: dict | None = None, *,
    snapshot: object = None, lessons: tuple = (),
) -> dict[str, dict[str, str]]:
    """Separate contamination of a dependency from a comparison requiring renewed evidence."""
    if defect_stage not in DEFECT_STAGES:
        raise ValueError("Unknown defect stage")
    if graph is None:
        if snapshot is None:
            raise ValueError("Supply a lineage graph or authority snapshot")
        graph = project_lineage(snapshot, lessons)
    nodes = {row["id"]: row for row in graph["nodes"]}
    root = affected_by
    if root not in nodes and (digest := _digest(root)):
        root = "artifact:" + digest
    if root not in nodes:
        raise ValueError("Affected reference is unavailable in this projection")
    outgoing = defaultdict(list)
    for edge in graph["edges"]:
        if edge["type"] in EDGE_TYPES and edge["from"] in nodes and edge["to"] in nodes:
            outgoing[edge["from"]].append((edge["to"], edge["type"]))
    strength = {root: 2}
    comparisons = set()
    queue = deque([root])
    while queue:
        current = queue.popleft()
        for target, relation in outgoing[current]:
            if defect_stage == "report":
                continue
            if (defect_stage in {"metric_code", "gate_rule"}
                    and relation in {"produces", "uses_artifact"} and current != root):
                continue
            if (defect_stage in {"metric_code", "gate_rule"}
                    and relation == "produces" and nodes[current]["kind"] == "attempt"):
                continue
            level = strength[current]
            if relation == "compared_to":
                level = 1
                comparisons.add(target)
            elif relation in {"derived_from", "stack"} and defect_stage != "train_data":
                level = 1
            if level > strength.get(target, 0):
                strength[target] = level
                queue.append(target)
    result = {}
    for key, row in nodes.items():
        level = strength.get(key, 0)
        classification = {
            2: "CONFIRMED_AFFECTED", 1: "POTENTIALLY_AFFECTED",
            0: "UNKNOWN_LEGACY" if row.get("legacy") else "UNAFFECTED",
        }[level]
        action = ACTIONS[defect_stage] if level == 2 else (
            "REVIEW_REQUIRED" if level or row.get("legacy") else "NONE"
        )
        if level == 1 and key in comparisons:
            if defect_stage == "metric_code":
                action = "RECOMPUTE_METRICS_ONLY"
            elif defect_stage == "gate_rule":
                action = "RECOMPUTE_GATE_ONLY"
            elif defect_stage in {"train_data", "infer_input"}:
                action = "REVIEW_REQUIRED"
        result[key] = {"classification": classification, "action": action}
    return result


def annotate_graph(
    graph: dict, affected_by: str | None = None, defect_stage: str | None = None,
) -> dict[str, object]:
    if bool(affected_by) != bool(defect_stage):
        raise ValueError("Specify both affected-by and defect-stage")
    blast = compute_blast_radius(affected_by, defect_stage, graph) if affected_by else {}
    rows = []
    for original in graph["nodes"]:
        row = dict(original)
        if row["id"] in blast:
            row.update(blast[row["id"]])
            if row["classification"] != "UNAFFECTED":
                row["review"] = "REVIEW_REQUIRED"
        rows.append(row)
    return {**graph, "nodes": rows, "edges": list(graph["edges"]), "blast_radius": blast}


def dag_layout(graph: dict) -> dict[str, object]:
    """Use an anchor spine, parallel spokes and converging multi-parent dependencies."""
    nodes = {row["id"]: dict(row) for row in graph["nodes"]}
    parents = {key: set() for key in nodes}
    for edge in graph["edges"]:
        if edge["from"] in nodes and edge["to"] in nodes:
            parents[edge["to"]].add(edge["from"])
    depths = {}
    try:
        order = TopologicalSorter({key: sorted(value) for key, value in sorted(parents.items())}).static_order()
        for key in order:
            depths[key] = 1 + max((depths[parent] for parent in parents[key]), default=-1)
    except CycleError:
        for index, key in enumerate(sorted(nodes)):
            depths[key] = index
            nodes[key]["review"] = "REVIEW_REQUIRED"
    columns = defaultdict(list)
    for key in nodes:
        columns[depths[key]].append(key)
    tallest = max((len(column) for column in columns.values()), default=1)
    for depth, column in sorted(columns.items()):
        column.sort(key=lambda key: (
            not nodes[key].get("is_anchor", False),
            not nodes[key].get("ready_to_stack", False),
            nodes[key].get("kind") == "artifact",
            key,
        ))
        center = (tallest - 1) * 62
        start = center - (len(column) - 1) * 62
        for index, key in enumerate(column):
            nodes[key]["x"] = 24 + 300 * depth
            nodes[key]["y"] = 96 + start + 124 * index
    return {
        **graph, "nodes": list(nodes.values()),
        "width": max(900, 48 + 300 * (max(depths.values(), default=0) + 1)),
        "height": 130 + 124 * tallest,
    }


def svg_dag(graph: dict) -> str:
    """Return standalone escaped SVG with an accessible decision legend."""
    data = dag_layout(graph)
    nodes = {row["id"]: row for row in data["nodes"]}
    summary = data.get("strategy_summary") or {}
    title = (
        f'{summary.get("mode", "Experiment lineage")} · '
        f'Anchor {summary.get("anchor_attempt_id") or "—"} · '
        f'Spokes {summary.get("fanout", 0)} · '
        f'Clean wins {summary.get("clean_wins_since_anchor", 0)}'
        f'/{summary.get("min_clean_wins_to_stack", "—")}'
    )
    if summary.get("ready_for_stack"):
        title += " · READY TO STACK"
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{data["width"]}" '
        f'height="{data["height"]}" role="img" aria-label="Experiment lineage">',
        '<defs><marker id="arrow" markerWidth="7" markerHeight="7" refX="6" refY="3" '
        'orient="auto"><path d="M0,0 L6,3 L0,6 Z" fill="#62758a"/></marker></defs>',
        f'<text x="24" y="28" font-size="16" font-family="sans-serif">{escape(title)}</text>',
        '<text x="24" y="55" font-size="12" font-family="sans-serif">'
        '⚓ Managed base · Solid dependency · Dashed comparison · Blue merge · Green clean GO · Amber review'
        '</text>',
    ]
    for edge in data["edges"]:
        a, b = nodes.get(edge["from"]), nodes.get(edge["to"])
        if a is None or b is None:
            continue
        x1, y1 = a["x"] + 240, a["y"] + 48
        x2, y2 = b["x"], b["y"] + 48
        middle = (x1 + x2) / 2
        dash = ' stroke-dasharray="5 4"' if edge["type"] == "compared_to" else ""
        color = "#2056a9" if edge["type"] == "stack" else "#62758a"
        width = 2.5 if edge["type"] == "stack" else 1.2
        parts.append(
            f'<path d="M{x1},{y1} C{middle},{y1} {middle},{y2} {x2},{y2}" '
            f'fill="none" stroke="{color}" stroke-width="{width}" marker-end="url(#arrow)"{dash}>'
            f'<title>{escape(str(edge["type"]))}</title></path>'
        )
    for row in nodes.values():
        color = "#fff1df" if row.get("review") else (
            "#ddf5e5" if row.get("ready_to_stack") else "#dce9ff" if row.get("is_anchor") else "#f2f6fb"
        )
        label = str(row.get("label") or row["id"])
        role = "⚓ ANCHOR" if row.get("is_anchor") else str(row.get("role") or row["kind"]).upper()
        delta = row.get("metric_delta")
        delta_text = f"{delta:+.5g}" if _number(delta) else "—"
        hours = row.get("gpu_hours")
        hour_text = f"{hours:.2f}" if _number(hours) else "—"
        labels = [
            label[:33],
            f'{role} · {row.get("verdict") or row["kind"]}',
            f'{row.get("eval_contract_id") or "—"} · Δ {delta_text} · GPU h {hour_text}',
            str(row.get("review") or ("READY TO STACK" if row.get("ready_to_stack") else "")
                or row.get("implementation_assessment") or ""),
        ]
        parts.append(
            f'<g transform="translate({row["x"]} {row["y"]})"><title>{escape(label)}</title>'
            f'<rect width="240" height="96" rx="8" fill="{color}" stroke="#8ca7c5"/>'
        )
        for index, line in enumerate(labels):
            parts.append(
                f'<text x="9" y="{18 + index * 21}" font-size="12" '
                f'font-family="sans-serif">{escape(line[:38])}</text>'
            )
        parts.append("</g>")
    return "".join(parts) + "</svg>"
