"""Unified Experiment Config & Lineage SSOT Index across native, wrapped and imported runs.

Joins native folded event logs, offline imported external manifests and wrapped external attempts
into a deterministic, protocol-scoped index with explicit validity states:
- VALID: current non-invalidated best/standalone evidence within its protocol_digest.
- SUPERSEDED: non-invalidated comparable evidence outperformed within the exact same protocol_digest.
- INVALIDATED: evidence explicitly withdrawn in the append-only Invalidation Ledger (never offered
  as a valid prior).
- PARTIAL_UNKNOWN: incomplete protocol, unverified scalar, or failed execution.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

from looplab.core.admission_registry import hypothesis_factor_fingerprint
from looplab.core.gate_contract import canonical_digest
from looplab.core.models import coerce_node_id
from looplab.core.redact import bounded_redacted_tree
from looplab.events.eventstore import EventStore
from looplab.events.invalidation import invalidated, node_evidence
from looplab.events.replay import fold
from looplab.events.replay_ctx import _MISSING, _event_generation

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _finite(value) -> bool:
    return type(value) in (int, float) and not isinstance(value, bool) and math.isfinite(value)


def _read_json_if_regular(path: Path) -> dict:
    try:
        if not path.is_file() or path.is_symlink():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _scorer_contract_token(task_snap: dict) -> str:
    """Derive a deterministic scorer/evaluator contract token when `eval` or `comparison_contract` exists."""
    comp = task_snap.get("comparison_contract")
    if isinstance(comp, dict):
        comp_clean = {k: v for k, v in comp.items() if v is not None and k != "direction"}
        if comp_clean:
            return f"contract:{canonical_digest(comp_clean)}"
    eval_spec = task_snap.get("eval")
    if isinstance(eval_spec, dict):
        relevant = {
            k: eval_spec.get(k)
            for k in ("command", "stages", "host_scorer", "metric", "metrics")
            if eval_spec.get(k) is not None
        }
        if relevant:
            return f"eval:{canonical_digest(relevant)}"
    return ""


def _protocol_digest(protocol: dict, *, allow_trusted_explicit: bool = False) -> str:
    """Compute a verified 64-hex protocol digest, returning `""` when incomplete or untrusted."""
    explicit = protocol.get("protocol_digest")
    dataset = str(protocol.get("dataset") or "").strip()
    metric_name = str(protocol.get("metric_name") or "").strip()
    direction = protocol.get("direction")
    evaluator = str(protocol.get("evaluator_digest") or "").strip()

    computed = ""
    if dataset and metric_name and direction in ("max", "min") and evaluator:
        computed = canonical_digest({
            "dataset": dataset,
            "metric_name": metric_name,
            "direction": direction,
            "evaluator": evaluator,
        })

    if explicit is not None and explicit != "":
        if not isinstance(explicit, str) or not _HEX64.fullmatch(explicit):
            return ""
        if computed and explicit == computed:
            return explicit
        if allow_trusted_explicit and direction in ("max", "min") and dataset and metric_name:
            return explicit
        return ""
    return computed


def _extract_features(config: dict) -> list[str]:
    raw = config.get("features", [])
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() else []
    if isinstance(raw, list):
        return sorted({str(item).strip() for item in raw if str(item).strip()})
    return []


def _extract_metric_name(task_snap: dict, state) -> str:
    snap_metric = task_snap.get("metric")
    if isinstance(snap_metric, str) and snap_metric.strip():
        return snap_metric.strip()
    if isinstance(snap_metric, dict) and isinstance(snap_metric.get("key"), str) and snap_metric["key"].strip():
        return snap_metric["key"].strip()
    eval_spec = task_snap.get("eval")
    if isinstance(eval_spec, dict):
        em = eval_spec.get("metric")
        if isinstance(em, str) and em.strip():
            return em.strip()
        if isinstance(em, dict) and isinstance(em.get("key"), str) and em["key"].strip():
            return em["key"].strip()
    if getattr(state, "metric_name", None):
        return str(state.metric_name).strip()
    return ""


def _native_entries(run_dir: Path) -> tuple[list[dict], dict[str, str]]:
    events_path = run_dir / "events.jsonl"
    if not events_path.is_file() or events_path.is_symlink():
        return [], {}
    events = EventStore(events_path).read_all()
    state = fold(events)
    withdrawals = invalidated(events)
    task_snap = _read_json_if_regular(run_dir / "task.snapshot.json")
    direction = state.direction or task_snap.get("direction")
    dataset = str(task_snap.get("dataset") or task_snap.get("name") or "").strip()
    metric_name = _extract_metric_name(task_snap, state)
    base_eval = str(task_snap.get("evaluator_digest") or task_snap.get("split") or "").strip()
    scorer_token = _scorer_contract_token(task_snap)
    if base_eval and scorer_token:
        default_eval = f"{base_eval}|{scorer_token}"
    else:
        default_eval = base_eval or scorer_token

    report_seqs = [ev.seq for ev in events if ev.type == "report_generated"]
    latest_report = f"{run_dir.name}:report:{report_seqs[-1]}" if report_seqs else None

    eff_by_generation: dict[tuple[int, int], dict] = {}
    for ev in events:
        if ev.type == "effective_config" and isinstance(ev.data, dict):
            nid = coerce_node_id(ev.data)
            stamped_gen = _event_generation(ev.data, legacy_attempt=True)
            if nid is None or stamped_gen is None:
                continue
            gen = 0 if stamped_gen is _MISSING else stamped_gen
            merged_cfg: dict = {}
            for key in ("values", "effective", "config"):
                part = ev.data.get(key)
                if isinstance(part, dict):
                    merged_cfg.update(part)
            if merged_cfg:
                eff_by_generation[(nid, gen)] = merged_cfg

    rows = []
    for node in sorted(state.nodes.values(), key=lambda n: n.id):
        params = dict(getattr(node.idea, "params", None) or {}) if node.idea else {}
        eff = eff_by_generation.get((node.id, node.attempt), {})
        concepts = list(state.node_concepts.get(node.id)
                        or (getattr(node.idea, "concepts", None) if node.idea else []) or [])
        arch_from_concepts = next(
            (c.split("/", 1)[1] for c in concepts
             if isinstance(c, str) and c.startswith(("architecture/", "backbone/")) and "/" in c),
            None,
        )
        feat_from_concepts = sorted({
            c.split("/", 1)[1] for c in concepts
            if isinstance(c, str) and c.startswith(("feature/", "features/")) and "/" in c
        })
        architecture = str(
            eff.get("architecture") or eff.get("backbone") or eff.get("model")
            or arch_from_concepts or task_snap.get("architecture") or "unspecified"
        ).strip()
        node_dataset = str(eff.get("dataset") or dataset).strip()
        eff_eval = str(eff.get("evaluator_digest") or eff.get("split") or "").strip()
        if eff_eval and scorer_token and eff_eval != default_eval:
            node_eval = f"{eff_eval}|{scorer_token}"
        else:
            node_eval = eff_eval or default_eval
        node_metric_name = str(eff.get("metric_name") or metric_name).strip()
        features = sorted(set(_extract_features(eff)) | set(feat_from_concepts))
        proto = {
            "dataset": node_dataset,
            "metric_name": node_metric_name,
            "direction": direction,
            "evaluator_digest": node_eval,
            "protocol_digest": eff.get("protocol_digest") if "protocol_digest" in eff else task_snap.get("protocol_digest"),
        }
        p_digest = _protocol_digest(proto, allow_trusted_explicit=True)
        ev_key = node_evidence(node.id, node.attempt)
        is_revoked = ev_key in withdrawals or ev_key in state.invalidated_evidence
        primary_metric = float(node.metric) if _finite(node.metric) else None
        recipe = {**params, **{k: v for k, v in eff.items() if k != "protocol_digest"}}
        if architecture != "unspecified":
            recipe.setdefault("architecture", architecture)
        if features:
            recipe.setdefault("features", features)
        factors = {
            **recipe,
            **({"dataset": node_dataset} if node_dataset else {}),
            **({"evaluator_digest": node_eval} if node_eval else {}),
        }
        fp = hypothesis_factor_fingerprint(factors)
        if is_revoked:
            status = "INVALIDATED"
        elif (primary_metric is None or not p_digest or direction not in ("max", "min")
              or str(node.status).endswith("failed")):
            status = "PARTIAL_UNKNOWN"
        else:
            status = "VALID"
        display_metric = node_metric_name or "primary"
        rows.append({
            "entry_id": f"native:{run_dir.name}:node:{node.id}:{node.attempt}",
            "run_id": state.run_id or run_dir.name,
            "source_mode": "native",
            "trust": "evaluator_verified" if primary_metric is not None and not is_revoked else None,
            "architecture": architecture,
            "dataset": node_dataset or "unspecified",
            "features": features,
            "recipe": bounded_redacted_tree(recipe, [8192], [256], env={}),
            "factor_fingerprint": fp,
            "protocol_digest": p_digest or None,
            "direction": direction if direction in ("max", "min") else "max",
            "metric_name": display_metric,
            "primary_metric": primary_metric,
            "metrics": ({display_metric: primary_metric} if primary_metric is not None else {}),
            "status": status,
            "valid_prior": False,
            "report_ref": latest_report,
            "artifact_refs": [],
        })
    return rows, withdrawals


def _imported_entries(run_dir: Path, withdrawals: dict[str, str]) -> list[dict]:
    imp_dir = run_dir / "imported-attempts"
    if not imp_dir.is_dir() or imp_dir.is_symlink():
        return []
    rows = []
    for path in sorted(imp_dir.glob("*.json")):
        raw = _read_json_if_regular(path)
        attempt_id = raw.get("attempt_id")
        if not isinstance(attempt_id, str) or raw.get("mode") != "imported":
            continue
        cfg = raw.get("config") if isinstance(raw.get("config"), dict) else {}
        metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
        architecture = str(cfg.get("architecture") or cfg.get("backbone") or "unspecified").strip()
        dataset = str(cfg.get("dataset") or "").strip()
        declared_metric = str(cfg.get("metric_name") or "").strip()
        metric_key = declared_metric or (str(next(iter(metrics), "primary")).strip() if len(metrics) == 1 else "")
        direction = cfg.get("direction")
        eval_id = str(cfg.get("evaluator_digest") or cfg.get("split") or "").strip()
        trust = raw.get("trust")
        proto = {
            "dataset": dataset,
            "metric_name": metric_key,
            "direction": direction,
            "evaluator_digest": eval_id,
            "protocol_digest": cfg.get("protocol_digest"),
        }
        p_digest = _protocol_digest(
            proto,
            allow_trusted_explicit=(trust == "evaluator_verified" and bool(raw.get("signature_verified"))),
        )
        primary_val = metrics.get(metric_key) if metric_key else None
        primary_metric = float(primary_val) if _finite(primary_val) else None
        ev_key = f"import:{attempt_id}"
        is_revoked = ev_key in withdrawals
        factors = {k: v for k, v in cfg.items() if k not in ("protocol_digest", "report_ref")}
        if not factors:
            factors = {"attempt_id": attempt_id, "architecture": architecture}
        fp = hypothesis_factor_fingerprint(factors)
        if is_revoked:
            status = "INVALIDATED"
        elif (raw.get("exit_code") != 0 or primary_metric is None or not p_digest
              or direction not in ("max", "min")
              or trust not in ("artifact_verified", "evaluator_verified")):
            status = "PARTIAL_UNKNOWN"
        else:
            status = "VALID"
        artifacts = raw.get("artifacts") if isinstance(raw.get("artifacts"), dict) else {}
        rows.append({
            "entry_id": f"imported:{run_dir.name}:{attempt_id}",
            "run_id": run_dir.name,
            "source_mode": "imported",
            "trust": None if is_revoked else trust,
            "architecture": architecture,
            "dataset": dataset or "unspecified",
            "features": _extract_features(cfg),
            "recipe": bounded_redacted_tree(cfg, [8192], [256], env={}),
            "factor_fingerprint": fp,
            "protocol_digest": p_digest or None,
            "direction": direction if direction in ("max", "min") else "max",
            "metric_name": metric_key or "primary",
            "primary_metric": primary_metric,
            "metrics": {k: float(v) for k, v in metrics.items() if _finite(v)},
            "status": status,
            "valid_prior": False,
            "report_ref": cfg.get("report_ref") if isinstance(cfg.get("report_ref"), str) else None,
            "artifact_refs": sorted(artifacts.keys()),
        })
    return rows


def _wrapped_entries(run_dir: Path, withdrawals: dict[str, str]) -> list[dict]:
    att_dir = run_dir / "attempts"
    if not att_dir.is_dir() or att_dir.is_symlink():
        return []
    rows = []
    for path in sorted(att_dir.glob("*.json")):
        raw = _read_json_if_regular(path)
        if raw.get("trust") != "external_observed":
            continue
        launch = raw.get("resolved_launch") if isinstance(raw.get("resolved_launch"), dict) else {}
        data_slice = launch.get("data_slice") if isinstance(launch.get("data_slice"), dict) else {}
        architecture = str(data_slice.get("architecture") or raw.get("name") or "unspecified").strip()
        dataset = str(data_slice.get("dataset") or "unspecified").strip()
        factors = dict(data_slice) if data_slice else {"wrapped_name": raw.get("name", path.stem)}
        fp = hypothesis_factor_fingerprint(factors)
        ev_key = f"wrap:{raw.get('name', run_dir.name)}:{path.stem}"
        status = "INVALIDATED" if ev_key in withdrawals else "PARTIAL_UNKNOWN"
        rows.append({
            "entry_id": ev_key,
            "run_id": run_dir.name,
            "source_mode": "wrapped",
            "trust": None if status == "INVALIDATED" else "external_observed",
            "architecture": architecture,
            "dataset": dataset,
            "features": _extract_features(data_slice),
            "recipe": bounded_redacted_tree(data_slice, [8192], [256], env={}),
            "factor_fingerprint": fp,
            "protocol_digest": None,
            "direction": "max",
            "metric_name": "primary",
            "primary_metric": None,
            "metrics": {},
            "status": status,
            "valid_prior": False,
            "report_ref": None,
            "artifact_refs": [
                c["path"] for c in launch.get("config_files", [])
                if isinstance(c, dict) and "path" in c
            ],
        })
    return rows


def _is_single_run_dir(directory: Path) -> bool:
    return (
        (directory / "events.jsonl").is_file()
        or (directory / "imported-attempts").is_dir()
        or (directory / "attempts").is_dir()
    )


def build_config_ssot_index(run_root: Path) -> dict:
    """Scan a runs directory (or single native/imported/wrapped run) into a Config SSOT Index."""
    root = Path(run_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("run_root must be an existing directory")
    entries: list[dict] = []
    candidates = [root] if _is_single_run_dir(root) else sorted(
        p for p in root.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
    )
    for run_dir in candidates:
        native_rows, withdrawals = _native_entries(run_dir)
        entries.extend(native_rows)
        entries.extend(_imported_entries(run_dir, withdrawals))
        entries.extend(_wrapped_entries(run_dir, withdrawals))

    by_protocol: dict[str, list[dict]] = {}
    for row in entries:
        if row["status"] == "VALID" and row["protocol_digest"] and row["primary_metric"] is not None:
            by_protocol.setdefault(row["protocol_digest"], []).append(row)

    for proto_rows in by_protocol.values():
        directions = {r["direction"] for r in proto_rows}
        metrics_set = {r["metric_name"] for r in proto_rows}
        if len(directions) > 1 or len(metrics_set) > 1:
            for row in proto_rows:
                row["status"] = "PARTIAL_UNKNOWN"
                row["valid_prior"] = False
            continue
        direction = proto_rows[0]["direction"]
        best_val = (max(r["primary_metric"] for r in proto_rows)
                    if direction == "max"
                    else min(r["primary_metric"] for r in proto_rows))
        leader_assigned = False
        for row in proto_rows:
            if row["primary_metric"] == best_val and not leader_assigned:
                row["status"] = "VALID"
                row["valid_prior"] = True
                leader_assigned = True
            else:
                row["status"] = "SUPERSEDED"
                row["valid_prior"] = True

    return {
        "version": 1,
        "total_entries": len(entries),
        "entries": entries,
        "index_digest": canonical_digest(entries),
    }


def query_config_ssot(
    index_or_root: dict | Path | str,
    *,
    architecture: str | None = None,
    dataset: str | None = None,
    feature: str | None = None,
    protocol_digest: str | None = None,
    candidate_factors: dict | None = None,
    new_factors: dict | None = None,
) -> dict:
    """Answer 'have we already tested X?' without conflating protocols or offering invalidated priors."""
    if protocol_digest is not None:
        if not isinstance(protocol_digest, str) or not _HEX64.fullmatch(protocol_digest):
            raise ValueError("protocol_digest must be a valid 64-character lowercase hex SHA-256")
    index = (index_or_root if isinstance(index_or_root, dict)
             else build_config_ssot_index(Path(index_or_root)))
    if not isinstance(index, dict) or index.get("version") != 1 or not isinstance(index.get("entries"), list):
        raise ValueError("invalid Config SSOT index")

    arch_q = architecture.strip().lower() if isinstance(architecture, str) and architecture.strip() else None
    ds_q = dataset.strip().lower() if isinstance(dataset, str) and dataset.strip() else None
    feat_q = feature.strip().lower() if isinstance(feature, str) and feature.strip() else None

    matched = []
    for entry in index["entries"]:
        if arch_q and entry["architecture"].lower() != arch_q:
            continue
        if ds_q and entry["dataset"].lower() != ds_q:
            continue
        if feat_q and feat_q not in {f.lower() for f in entry.get("features", [])}:
            continue
        comparability = (
            "unknown_protocol" if not entry.get("protocol_digest")
            else ("comparable" if protocol_digest is None or entry["protocol_digest"] == protocol_digest
                  else "incomparable_protocol")
        )
        matched.append({**entry, "comparability": comparability})

    comparable_priors = [
        row for row in matched
        if row["valid_prior"] is True
        and row["status"] in ("VALID", "SUPERSEDED")
        and row["comparability"] == "comparable"
    ]
    invalidated_matches = [row for row in matched if row["status"] == "INVALIDATED"]
    protocol_groups: dict[str, list[str]] = {}
    for row in matched:
        key = row.get("protocol_digest") or f"unscoped:{row['entry_id']}"
        protocol_groups.setdefault(key, []).append(row["entry_id"])

    proposal_verdict = "untested"
    if candidate_factors is not None:
        base_fp = hypothesis_factor_fingerprint(candidate_factors)
        effective_fp = base_fp
        if new_factors:
            effective_fp = hypothesis_factor_fingerprint({**candidate_factors, **new_factors})
        prior_same_fp = [
            row for row in matched
            if row["factor_fingerprint"] == effective_fp
            and (protocol_digest is None or row.get("protocol_digest") == protocol_digest)
        ]
        if any(row["status"] in ("VALID", "SUPERSEDED") for row in prior_same_fp):
            proposal_verdict = "duplicate_blocked" if effective_fp == base_fp else "differentiated_allowed"
        elif any(row["status"] == "INVALIDATED" for row in prior_same_fp):
            proposal_verdict = "prior_invalidated_requires_fix_or_new_factor"
        elif effective_fp != base_fp:
            proposal_verdict = "differentiated_allowed"

    return {
        "version": 1,
        "match_count": len(matched),
        "matches": matched,
        "valid_priors": comparable_priors,
        "invalidated_matches": invalidated_matches,
        "protocol_groups": protocol_groups,
        "proposal_verdict": proposal_verdict,
    }


__all__ = ["build_config_ssot_index", "query_config_ssot"]
