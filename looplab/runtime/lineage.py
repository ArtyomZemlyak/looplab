"""Read-only lineage derived from authority snapshots and visible knowledge facts."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from graphlib import CycleError, TopologicalSorter
from html import escape
from math import isfinite
import re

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


def _wire(value):
    return d.to_wire(value)


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _digest(value):
    if isinstance(value, Mapping):
        value = value.get("sha256")
    if not isinstance(value, str):
        return None
    value = value.removeprefix("artifact:").removeprefix("sha256:").lower()
    return value if re.fullmatch("[0-9a-f]{64}", value) else None


def _branch(row):
    row = _mapping(row)
    payload = _mapping(row.get("payload", row))
    if not payload.get("applicability_scope") and isinstance(row.get("data"), Mapping):
        payload = row["data"]
    scope = _mapping(payload.get("applicability_scope"))
    return _mapping(scope.get("looplab_branch"))


def branch_verdict(attempt_id, decision, summary, *, impl="CLEAN", scope="implementation",
                   parent_attempt_ids=()) -> d.BranchVerdict:
    return d.BranchVerdict(
        attempt_id, d.BranchDecision(decision), summary, d.ImplementationAssessment(impl),
        d.VerdictScope(scope), tuple(parent_attempt_ids),
    )


def lesson_payload(attempt_id: str, metadata: Mapping, evidence_refs: Iterable[str]) -> dict:
    """Encode lineage in the existing authenticated, append-only lesson channel."""
    branch = dict(metadata)
    branch["attempt_id"] = attempt_id
    decision = branch.get("decision")
    implementation = branch.get("impl_status", "CLEAN")
    if decision:
        verdict = branch_verdict(
            attempt_id, decision, branch.get("summary", ""),
            impl=implementation, scope=branch.get("verdict_scope", "implementation"),
            parent_attempt_ids=branch.get("parent_attempt_ids", ()),
        )
        branch.update(_wire(verdict))
        decision = verdict.decision
    status = {
        "CLEAN": "VALID_IMPL", "INERT_PATH": "INERT_PATH",
        "LEAKAGE_DETECTED": "LEAKY_IMPL", "DEFECTIVE_IMPL": "REFUTED_DESIGN_INSTANCE",
    }.get(implementation)
    if status is None:
        raise ValueError("Unknown implementation assessment")
    direction = "INCONCLUSIVE"
    if implementation != "CLEAN":
        direction = "UNTESTED_DUE_TO_IMPL"
    elif decision in ("GO", "STACK"):
        direction = "SUPPORTED"
    elif decision == "KILL" and branch.get("verdict_scope") == "hypothesis":
        direction = "REFUTED"
    evidence = tuple(dict.fromkeys(evidence_refs))
    if not evidence:
        raise ValueError("A branch record needs authority evidence")
    return {
        "lesson_id": "branch-" + d.content_digest((attempt_id, branch, evidence)),
        "direction_assessment": direction,
        "implementation_status": status,
        "applicability_scope": {"looplab_branch": branch},
        "evidence_refs": list(evidence),
    }


def project_lineage(snapshot, lessons=(), knowledge_edges=(), *, study_id=None, domain=None) -> dict[str, object]:
    """All edges point from the dependency to its consumer."""
    data = _wire(snapshot)
    studies = {s["study_id"]: s for s in data.get("studies", ())}
    attempts = {
        row["attempt_id"]: row for row in data.get("attempts", ())
        if (study_id is None or row.get("study_id") == study_id)
        and (domain is None or studies.get(row.get("study_id"), {}).get("domain_id") == domain)
    }
    experiments = {r["experiment_id"]: r for r in data.get("experiments", ())}
    cards = {r["card_id"]: r for r in data.get("cards", ())}
    controls = {}
    for row in sorted(attempts.values(), key=lambda x: (x.get("attempt_no", 1), x["attempt_id"])):
        controls.setdefault(row["experiment_id"], row["attempt_id"])

    facts = defaultdict(list)
    for item in _wire(tuple(lessons)):
        branch = _branch(item)
        if branch.get("attempt_id") in attempts:
            facts[branch["attempt_id"]].append(branch)
    nodes = {}
    edges = set()

    def edge(source, target, kind) -> None:
        if isinstance(source, str) and isinstance(target, str) and source != target:
            edges.add((source, target, kind))

    def artifact(value) -> str | None:
        digest = _digest(value)
        if digest is None:
            return None
        key = "artifact:" + digest
        nodes.setdefault(key, {"id": key, "kind": "artifact", "label": digest[:12]})
        return key

    for identity, row in sorted(attempts.items()):
        experiment = experiments.get(row["experiment_id"], {})
        card = cards.get(experiment.get("card_id"), {})
        dependencies = _mapping(card.get("depends_on"))
        parents = list(row.get("parent_attempt_ids", ()))
        parents.extend(dependencies.get("parent_attempt_ids", ()))
        for parent in (row.get("parent_attempt_id"), dependencies.get("parent_attempt_id")):
            if parent:
                parents.append(parent)
        comparisons = list(row.get("compared_to", ()))
        control = controls.get(experiment.get("control_exp_id"))
        if control and control != identity:
            comparisons.append(control)
        hypothesis = row.get("hypothesis_id") or card.get("hypothesis_id")
        verdicts = []
        for fact in facts[identity]:
            parents.extend(fact.get("parent_attempt_ids", ()))
            comparisons.extend(fact.get("compared_to", ()))
            hypothesis = fact.get("hypothesis_id") or hypothesis
            if fact.get("decision"):
                try:
                    verdicts.append(_wire(branch_verdict(
                        identity, fact["decision"], fact.get("summary", ""),
                        impl=fact.get("impl_status", "NOT_CHECKED"),
                        scope=fact.get("verdict_scope", "implementation"),
                        parent_attempt_ids=fact.get("parent_attempt_ids", ()),
                    )))
                except (TypeError, ValueError):
                    continue
        parents = list(dict.fromkeys(parents))
        comparisons = list(dict.fromkeys(comparisons))
        decisions = {v["decision"] for v in verdicts}
        verdict = next(iter(decisions)) if len(decisions) == 1 else (
            "REVIEW_REQUIRED" if decisions else row.get("scientific_assessment", "PENDING")
        )
        impl = row.get("impl_status") or row.get("implementation_assessment", "NOT_CHECKED")
        if verdicts:
            impls = {v["impl_status"] for v in verdicts}
            impl = next(iter(impls)) if len(impls) == 1 else "NOT_CHECKED"
        if verdict == "KILL" and impl not in ("CLEAN", "NOT_CHECKED"):
            verdict = "PIVOT"
        unresolved = [p for p in (*parents, *comparisons) if p not in attempts]
        for parent in parents:
            if parent in attempts:
                edge(parent, identity, "stack" if len(parents) > 1 else "derived_from")
        for compared in comparisons:
            if compared in attempts:
                edge(compared, identity, "compared_to")
        valid = {"VALID_OBSERVED", "VALID_PROTECTED"}
        delta = None
        endpoint = _mapping(experiment.get("eval_contract")).get("endpoint")
        if endpoint and len(comparisons) == 1 and comparisons[0] in attempts:
            baseline = attempts[comparisons[0]]
            baseline_exp = experiments.get(baseline["experiment_id"], {})
            a = _mapping(row.get("metrics")).get(endpoint)
            b = _mapping(baseline.get("metrics")).get(endpoint)
            if (experiment.get("eval_contract") == baseline_exp.get("eval_contract")
                and row.get("measurement_validity") in valid
                and row.get("measurement_validity") == baseline.get("measurement_validity")
                and row.get("state") in ("SUCCEEDED", "REUSED")
                and baseline.get("state") in ("SUCCEEDED", "REUSED")
                and type(a) in (float, int) and type(b) in (float, int)):
                try:
                    difference = a - b
                    if isfinite(difference):
                        delta = difference
                except OverflowError:
                    pass
        nodes[identity] = {
            "id": identity, "kind": "attempt", "label": experiment.get("arm_name", identity),
            "study_id": row.get("study_id"), "state": row.get("state"),
            "hypothesis_id": hypothesis, "parent_attempt_ids": parents,
            "verdict": verdict, "verdicts": verdicts, "impl_status": impl,
            "metric_delta": delta, "gpu_hours": row.get("device_hours_spent", 0),
            "review": "REVIEW_REQUIRED" if unresolved or len(decisions) > 1 else None,
            "legacy": bool(unresolved) or (
                not parents and not comparisons and not facts[identity]
                and not row.get("source_digest") and not row.get("artifact_refs")
            ),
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
        source = stage.get("reused_from_attempt")
        if source in attempts:
            edge(source, target, "derived_from")
        if key := artifact(stage.get("checkpoint_ref")):
            edge(target, key, "produces")

    for item in _wire(tuple(knowledge_edges)):
        source, target = item.get("source_id"), item.get("target_id")
        kind = item.get("edge_type_id")
        if source in nodes and target in nodes and kind in EDGE_TYPES:
            if kind in {"derived_from", "stack", "compared_to", "uses_artifact"}:
                source, target = target, source
            edge(source, target, kind)
    return {
        "nodes": [nodes[key] for key in sorted(nodes)],
        "edges": [{"from": a, "to": b, "type": kind} for a, b, kind in sorted(edges)],
    }


def compute_blast_radius(
    affected_by: str, defect_stage: str, graph=None, *, snapshot=None, lessons=(),
) -> dict[str, dict[str, str]]:
    """Propagate evidence downstream without changing or deleting authority history."""
    if defect_stage not in DEFECT_STAGES:
        raise ValueError("Unknown defect stage")
    if graph is None:
        if snapshot is None:
            raise ValueError("Supply a lineage graph or authority snapshot")
        graph = project_lineage(snapshot, lessons)
    nodes = {row["id"]: dict(row) for row in graph["nodes"]}
    root = affected_by
    if root not in nodes and "artifact:" + root in nodes:
        root = "artifact:" + root
    if root not in nodes:
        raise ValueError("Affected reference is unavailable in this projection")
    outgoing = defaultdict(list)
    for edge in graph["edges"]:
        if edge["type"] not in EDGE_TYPES:
            continue
        if edge["from"] in nodes and edge["to"] in nodes:
            outgoing[edge["from"]].append((edge["to"], edge["type"]))
    strength = {root: 2}
    queue = deque([root])
    while queue:
        current = queue.popleft()
        for target, relation in outgoing[current]:
            if defect_stage == "report":
                continue
            if defect_stage in ("metric_code", "gate_rule") and relation in ("produces", "uses_artifact"):
                continue
            level = strength[current]
            if relation == "compared_to" or (
                defect_stage != "train_data" and relation in ("derived_from", "stack")
            ):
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
        if level == 1 and any(e["to"] == key and e["type"] == "compared_to"
                              and e["from"] in strength for e in graph["edges"]):
            action = "RECOMPUTE_METRICS_ONLY" if defect_stage != "gate_rule" else "RECOMPUTE_GATE_ONLY"
        result[key] = {"classification": classification, "action": action}
    return result


def annotate_graph(graph, affected_by=None, defect_stage=None) -> dict[str, object]:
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
    return {"nodes": rows, "edges": list(graph["edges"]), "blast_radius": blast}


def dag_layout(graph) -> dict[str, object]:
    """Compute stable coordinates; render cycles as reviewable rows."""
    nodes = {row["id"]: dict(row) for row in graph["nodes"]}
    parents = {key: set() for key in nodes}
    for edge in graph["edges"]:
        if edge["from"] in nodes and edge["to"] in nodes:
            parents[edge["to"]].add(edge["from"])
    depths = {}
    try:
        order = TopologicalSorter({k: sorted(v) for k, v in sorted(parents.items())}).static_order()
        for key in order:
            depths[key] = 1 + max((depths[parent] for parent in parents[key]), default=-1)
    except CycleError:
        for index, key in enumerate(sorted(nodes)):
            depths[key] = index
            nodes[key]["review"] = "REVIEW_REQUIRED"
    counts = defaultdict(int)
    for key in sorted(nodes, key=lambda item: (depths[item], item)):
        depth = depths[key]
        nodes[key]["x"] = 20 + 270 * depth
        nodes[key]["y"] = 20 + 114 * counts[depth]
        counts[depth] += 1
    return {
        **graph, "nodes": list(nodes.values()),
        "width": 40 + 270 * (max(depths.values(), default=0) + 1),
        "height": 40 + 114 * max(counts.values(), default=1),
    }


def svg_dag(graph) -> str:
    """Return self-contained SVG. User-controlled values are text only."""
    data = dag_layout(graph)
    nodes = {row["id"]: row for row in data["nodes"]}
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{data["width"]}" '
        f'height="{data["height"]}" role="img" aria-label="Experiment lineage">',
        '<defs><marker id="arrow" markerWidth="7" markerHeight="7" refX="6" refY="3" '
        'orient="auto"><path d="M0,0 L6,3 L0,6 Z" fill="#62758a"/></marker></defs>',
    ]
    for edge in data["edges"]:
        a, b = nodes.get(edge["from"]), nodes.get(edge["to"])
        if a is None or b is None:
            continue
        dash = ' stroke-dasharray="5 4"' if edge["type"] == "compared_to" else ""
        parts.append(
            f'<path d="M{a["x"]+220},{a["y"]+40} L{b["x"]},{b["y"]+40}" '
            f'fill="none" stroke="#62758a" marker-end="url(#arrow)"{dash}>'
            f'<title>{escape(str(edge["type"]))}</title></path>'
        )
    for row in nodes.values():
        x, y = row["x"], row["y"]
        color = "#fff1df" if row.get("review") else "#edf4ff"
        parts.append(f'<g transform="translate({x} {y})"><rect width="220" height="88" '
                     f'rx="8" fill="{color}" stroke="#8ca7c5"/>')
        labels = [
            str(row.get("label") or row["id"])[:31],
            str(row.get("verdict") or row["kind"]),
            f'Δ {row.get("metric_delta")} · GPU h {row.get("gpu_hours", "—")}',
            str(row.get("review") or row.get("classification") or ""),
        ]
        for index, label in enumerate(labels):
            parts.append(f'<text x="9" y="{18 + index * 19}" font-size="12" '
                         f'font-family="sans-serif">{escape(label)}</text>')
        parts.append("</g>")
    return "".join(parts) + "</svg>"
