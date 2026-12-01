"""Domain-neutral versioned Rulepack plugin contract and external CPU Red-Team panel receipts.

Provides two tightly integrated governance capabilities without hardcoding project-specific skills:
1. Versioned Reporting Rulepacks (``validate_rulepack``, ``run_rulepack_negative_selftests``,
   ``validate_report_against_rulepack``): executes built-in programmatic negative self-tests to
   prove the rulepack catches broken local links/media, mixed cohorts within a comparison table,
   size-budget overruns and withdrawn/stale evidence numbers (wired through the Invalidation Ledger
   including explicit claim and export-receipt dependencies) before permitting report export.
2. External CPU Red-Team Panel Receipts (``record_cpu_panel_receipt``,
   ``project_cpu_panel_receipts``): records multi-auditor + arbiter receipts bound to exact
   ``(run_uid, generation, evidence_revision)`` and explicit ``evidence_refs``. Receipts carry
   ``gpu_launch_granted=False`` and ``skills_mutated=False`` — they never allocate GPUs, never
   mutate skill files or budgets, and automatically transition to ``STALE`` when run evidence
   advances or any cited evidence item is invalidated.
"""
from __future__ import annotations

import json
import math
import re
import tempfile
import time
from pathlib import Path

from looplab.core.atomicio import append_jsonl_bytes_locked
from looplab.core.errors import ConfigRefusal
from looplab.core.gate_contract import canonical_digest
from looplab.core.redact import bounded_redacted_tree
from looplab.events.eventstore import Event, EventStore, interprocess_lock
from looplab.events.invalidation import invalidated, node_evidence, validate_publication
from looplab.events.replay import fold
from looplab.events.run_generation import run_generation_token
from looplab.harness.obligations import evidence_revision

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
PANEL_LEDGER = "cpu_panel_receipts.jsonl"


class RulepackValidationError(ConfigRefusal):
    """Raised when a Rulepack definition, its negative self-tests, or a checked report fails."""

    def __init__(self, code: str, message: str, *, defects: list[dict] | None = None):
        self.code = code
        self.defects = list(defects or [])
        super().__init__(message)


def validate_rulepack(raw: dict) -> dict:
    """Validate a domain-neutral v1 Rulepack plugin manifest."""
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
        raise RulepackValidationError("rulepack_invalid", "rulepack must be a version 1 object")
    rp_id = raw.get("rulepack_id")
    rp_ver = raw.get("rulepack_version")
    rules = raw.get("report_rules")
    if (not isinstance(rp_id, str) or not _ID_RE.fullmatch(rp_id)
            or not isinstance(rp_ver, str) or not rp_ver.strip()
            or not isinstance(rules, dict)):
        raise RulepackValidationError("rulepack_invalid", "invalid rulepack identity or report_rules")
    max_bytes = rules.get("max_body_bytes", 131072)
    if type(max_bytes) is not int or not 256 <= max_bytes <= 10 * 1024 * 1024:
        raise RulepackValidationError("rulepack_invalid", "max_body_bytes must be within 256..10485760")
    forbidden = rules.get("forbidden_patterns", [])
    if not isinstance(forbidden, list) or any(not isinstance(p, str) or not p for p in forbidden):
        raise RulepackValidationError("rulepack_invalid", "forbidden_patterns must be non-empty strings")
    for pattern in forbidden:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise RulepackValidationError("rulepack_invalid", f"invalid regex {pattern!r}: {exc}") from exc
    normalized = {
        "version": 1,
        "rulepack_id": rp_id,
        "rulepack_version": rp_ver.strip(),
        "report_rules": {
            "max_body_bytes": max_bytes,
            "require_resolvable_links": bool(rules.get("require_resolvable_links", True)),
            "require_uniform_cohort_per_table": bool(rules.get("require_uniform_cohort_per_table", True)),
            "require_synced_evidence": bool(rules.get("require_synced_evidence", True)),
            "forbidden_patterns": list(forbidden),
        },
    }
    return {**normalized, "rulepack_sha256": canonical_digest(normalized)}


def _inspect_report_defects(
    report: dict,
    *,
    rulepack: dict,
    workspace: Path | None,
    events: list,
    state,
    extra_dependencies: dict[str, list[str]] | None = None,
    available_evidence: set[str] | None = None,
) -> list[dict]:
    rules = rulepack["report_rules"]
    defects: list[dict] = []
    body = str(report.get("body") or report.get("markdown") or "")
    if len(body.encode("utf-8")) > rules["max_body_bytes"]:
        defects.append({
            "code": "size_budget_exceeded",
            "detail": f"report body exceeds {rules['max_body_bytes']} bytes",
        })

    for pattern in rules["forbidden_patterns"]:
        if re.search(pattern, body):
            defects.append({"code": "forbidden_pattern_matched", "pattern": pattern})

    if rules["require_resolvable_links"]:
        root = Path(workspace).resolve() if workspace is not None else None
        for target in _MD_LINK_RE.findall(body):
            clean = target.strip().split("#", 1)[0].strip()
            if not clean or clean.startswith(("http://", "https://", "mailto:", "conversation://")):
                continue
            if clean.startswith("file://"):
                candidate = Path(clean.removeprefix("file://"))
            elif root is not None:
                candidate = root / clean
            else:
                defects.append({"code": "broken_link", "target": clean})
                continue
            try:
                resolved = candidate.resolve(strict=True)
                if root is not None and not clean.startswith("file://") and not resolved.is_relative_to(root):
                    raise ValueError("escapes workspace")
                if not resolved.is_file() or resolved.stat().st_size == 0:
                    raise ValueError("missing or empty target")
                if resolved.suffix.lower() == ".png" and not resolved.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
                    defects.append({"code": "corrupt_media_attachment", "target": clean})
            except (OSError, ValueError):
                defects.append({"code": "broken_link", "target": clean})

    if rules["require_uniform_cohort_per_table"]:
        tables = report.get("comparison_tables") or []
        if not isinstance(tables, list):
            defects.append({"code": "invalid_comparison_tables", "detail": "comparison_tables must be a list"})
        else:
            for idx, table in enumerate(tables):
                if not isinstance(table, dict):
                    continue
                rows = table.get("rows") or []
                cohorts = {
                    str(row.get("cohort_id") or row.get("protocol_digest"))
                    for row in rows
                    if isinstance(row, dict) and (row.get("cohort_id") or row.get("protocol_digest"))
                }
                if len(cohorts) > 1:
                    defects.append({
                        "code": "cohort_mixing",
                        "table_id": table.get("table_id", f"table_{idx}"),
                        "cohorts": sorted(cohorts),
                    })

    if rules["require_synced_evidence"]:
        deps: dict[str, list[str]] = {
            k: list(v) for k, v in (extra_dependencies or {}).items()
        }
        known_evidence = set(available_evidence or ())
        if state is not None:
            for node in state.evaluated_nodes():
                ev_id = node_evidence(node.id, node.attempt)
                if ev_id not in state.invalidated_evidence:
                    known_evidence.add(ev_id)

        report_subject = str(report.get("report_id") or "export:report")
        report_deps: list[str] = list(report.get("claim_refs") or [])

        km = report.get("key_metrics") or {}
        node_refs = list(km.get("nodes") or [])
        baseline_id = km.get("baseline_node_id")
        if baseline_id is not None and not any(
            isinstance(r, dict) and r.get("node_id") == baseline_id for r in node_refs
        ):
            node_refs.append({"node_id": baseline_id})

        for ref in node_refs:
            if not isinstance(ref, dict) or type(ref.get("node_id")) is not int:
                defects.append({"code": "invalid_node_reference", "ref": ref})
                continue
            nid = ref["node_id"]
            node = state.nodes.get(nid) if state is not None else None
            gen = ref.get("node_generation", getattr(node, "attempt", 0))
            ev_key = node_evidence(nid, gen if type(gen) is int else 0)
            report_deps.append(ev_key)
            if node is None or getattr(node, "attempt", None) != gen:
                defects.append({"code": "stale_node_generation", "node_id": nid})
                continue
            if "reported_metric" in ref and node.metric is not None:
                if not math.isclose(float(ref["reported_metric"]), float(node.metric), rel_tol=1e-6, abs_tol=1e-9):
                    defects.append({
                        "code": "stale_reported_number",
                        "node_id": nid,
                        "reported": ref["reported_metric"],
                        "actual": node.metric,
                    })

        if report_deps or report_subject in deps:
            merged_deps = dict(deps)
            merged_deps[report_subject] = sorted(set(merged_deps.get(report_subject, [])) | set(report_deps))
            try:
                validate_publication(
                    report_subject,
                    dependencies=merged_deps,
                    evidence=known_evidence,
                    events=events,
                )
            except ValueError as exc:
                defects.append({"code": "invalidated_or_unsynced_lineage", "detail": str(exc)})

    return defects


def run_rulepack_negative_selftests(rulepack_raw: dict) -> dict:
    """Programmatically verify that the Rulepack catches synthetic corruptions before export."""
    rulepack = validate_rulepack(rulepack_raw)
    rules = rulepack["report_rules"]
    checks_run = []

    with tempfile.TemporaryDirectory(prefix="looplab-rulepack-selftest-") as tmp:
        ws = Path(tmp)
        events = [
            Event(seq=0, ts=1.0, type="run_started",
                  data={"direction": "max", "run_id": "selftest", "run_uid": "u-self"}),
            Event(seq=1, ts=2.0, type="node_created",
                  data={"node_id": 0, "idea": {"operator": "draft"},
                        "code": "", "files": {}, "operator": "draft", "parent_ids": []}),
            Event(seq=2, ts=3.0, type="node_evaluated",
                  data={"node_id": 0, "metric": 0.50}),
            Event(seq=3, ts=4.0, type="evidence_invalidated",
                  data={"subject": "node:0:0", "reason": "synthetic revocation"}),
        ]
        state = fold(events)

        if rules["require_resolvable_links"]:
            d_link = _inspect_report_defects(
                {"body": "See [missing chart](figures/nonexistent.png)."},
                rulepack=rulepack, workspace=ws, events=[], state=None,
            )
            if not any(d["code"] == "broken_link" for d in d_link):
                raise RulepackValidationError("selftest_failed", "rulepack failed broken_link negative self-test")
            checks_run.append("broken_link")

            bad_png = ws / "corrupt.png"
            bad_png.write_bytes(b"NOT-A-VALID-PNG")
            d_media = _inspect_report_defects(
                {"body": "Chart: [corrupt](corrupt.png)"},
                rulepack=rulepack, workspace=ws, events=[], state=None,
            )
            if not any(d["code"] == "corrupt_media_attachment" for d in d_media):
                raise RulepackValidationError("selftest_failed", "rulepack failed corrupt_media negative self-test")
            checks_run.append("corrupt_media_attachment")

        if rules["require_uniform_cohort_per_table"]:
            d_cohort = _inspect_report_defects(
                {"body": "ok", "comparison_tables": [{
                    "table_id": "main",
                    "rows": [
                        {"arm": "A", "cohort_id": "cohort-strict-v1", "score": 0.25},
                        {"arm": "B", "cohort_id": "cohort-leaky-v0", "score": 0.41},
                    ],
                }]},
                rulepack=rulepack, workspace=ws, events=[], state=None,
            )
            if not any(d["code"] == "cohort_mixing" for d in d_cohort):
                raise RulepackValidationError("selftest_failed", "rulepack failed cohort_mixing negative self-test")
            checks_run.append("cohort_mixing")

        if rules["require_synced_evidence"]:
            d_revoked = _inspect_report_defects(
                {"report_id": "export:self", "body": "ok",
                 "key_metrics": {"nodes": [{"node_id": 0, "node_generation": 0, "reported_metric": 0.50}]}},
                rulepack=rulepack, workspace=ws, events=events, state=state,
            )
            if not any(d["code"] == "invalidated_or_unsynced_lineage" for d in d_revoked):
                raise RulepackValidationError(
                    "selftest_failed", "rulepack failed invalidated_lineage negative self-test"
                )
            checks_run.append("invalidated_or_unsynced_lineage")

    return {
        "passed": True,
        "rulepack_id": rulepack["rulepack_id"],
        "rulepack_sha256": rulepack["rulepack_sha256"],
        "negative_checks_verified": checks_run,
    }


def validate_report_against_rulepack(
    report: dict,
    *,
    rulepack: dict,
    run_dir: Path | None = None,
    workspace: Path | None = None,
    events: list | None = None,
    extra_dependencies: dict[str, list[str]] | None = None,
    available_evidence: set[str] | None = None,
) -> dict:
    """Run negative self-tests first, then gate the target report prior to export/publication."""
    validated_pack = validate_rulepack(rulepack)
    selftest = run_rulepack_negative_selftests(validated_pack)
    if events is None and run_dir is not None and (Path(run_dir) / "events.jsonl").is_file():
        events = EventStore(Path(run_dir) / "events.jsonl").read_all()
    events = list(events or [])
    state = fold(events) if events else None
    effective_ws = workspace if workspace is not None else run_dir
    defects = _inspect_report_defects(
        report,
        rulepack=validated_pack,
        workspace=effective_ws,
        events=events,
        state=state,
        extra_dependencies=extra_dependencies,
        available_evidence=available_evidence,
    )
    if defects:
        codes = ", ".join(sorted({d["code"] for d in defects}))
        raise RulepackValidationError(
            "report_blocked_by_rulepack",
            f"report blocked by rulepack {validated_pack['rulepack_id']!r}: {codes}",
            defects=defects,
        )
    return {
        "ok": True,
        "rulepack_id": validated_pack["rulepack_id"],
        "rulepack_sha256": validated_pack["rulepack_sha256"],
        "selftest": selftest,
        "report_digest": canonical_digest(report),
    }


def record_cpu_panel_receipt(
    run_dir: Path,
    *,
    panel_id: str,
    rulepack: dict,
    expected_generation: str,
    auditor_findings: list[dict],
    arbiter_verdict: dict,
    nominated_next_step: dict | None = None,
    evidence_refs: list[str] | None = None,
    skill_patch_proposals: list[dict] | None = None,
) -> dict:
    """Persist an external CPU Red-Team panel receipt without granting GPU or mutating skills."""
    rd = Path(run_dir).resolve(strict=True)
    validated_pack = validate_rulepack(rulepack)
    if not isinstance(panel_id, str) or not _ID_RE.fullmatch(panel_id):
        raise RulepackValidationError("panel_invalid", "invalid panel_id")
    if not isinstance(auditor_findings, list) or not auditor_findings:
        raise RulepackValidationError("panel_invalid", "auditor_findings must be a non-empty list")
    if not isinstance(arbiter_verdict, dict) or not str(arbiter_verdict.get("summary") or "").strip():
        raise RulepackValidationError("panel_invalid", "arbiter_verdict requires a non-empty summary")

    events = EventStore(rd / "events.jsonl").read_all()
    current_gen = run_generation_token(events)
    if not current_gen or current_gen != str(expected_generation).lower():
        raise RulepackValidationError("generation_mismatch",
                                      "CPU panel receipt expected_generation does not match current run")
    state = fold(events)
    ev_rev = evidence_revision(state)
    refs = sorted({str(r).strip() for r in (evidence_refs or []) if str(r).strip()})
    withdrawals = invalidated(events)
    for ref in refs:
        if ref in withdrawals:
            raise RulepackValidationError("cited_evidence_invalidated",
                                          f"CPU panel receipt cites already-invalidated evidence {ref!r}")

    nomination = None
    if nominated_next_step is not None:
        if not isinstance(nominated_next_step, dict) or not str(nominated_next_step.get("hypothesis") or "").strip():
            raise RulepackValidationError("nomination_invalid",
                                          "nominated_next_step requires a non-empty hypothesis")
        nomination = {
            **bounded_redacted_tree(nominated_next_step, [8192], [128]),
            "authority": "advisory_nomination_only",
            "gpu_launch_granted": False,
            "budget_mutated": False,
            "skills_mutated": False,
        }

    proposals = bounded_redacted_tree(skill_patch_proposals or [], [8192], [128])
    ledger_path = rd / PANEL_LEDGER
    with interprocess_lock(Path(str(ledger_path) + ".lock"), required=True):
        existing_lines = (
            [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            if ledger_path.is_file() else []
        )
        for row in existing_lines:
            if row.get("panel_id") == panel_id:
                return {**row, "replayed": True}
        record = {
            "version": 1,
            "panel_id": panel_id,
            "rulepack_id": validated_pack["rulepack_id"],
            "rulepack_version": validated_pack["rulepack_version"],
            "rulepack_sha256": validated_pack["rulepack_sha256"],
            "run_uid": state.run_uid,
            "generation": current_gen,
            "evidence_revision": ev_rev,
            "evidence_refs": refs,
            "auditor_findings": bounded_redacted_tree(auditor_findings, [16384], [256]),
            "arbiter_verdict": bounded_redacted_tree(arbiter_verdict, [8192], [128]),
            "nominated_next_step": nomination,
            "skill_patch_proposals": proposals,
            "gpu_launch_granted": False,
            "budget_mutated": False,
            "skills_mutated": False,
            "recorded_at": time.time(),
        }
        record["receipt_sha256"] = canonical_digest(record)
        append_jsonl_bytes_locked(
            ledger_path,
            json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n",
        )
        return {**record, "replayed": False}


def project_cpu_panel_receipts(
    run_dir: Path,
    *,
    dependencies: dict[str, list[str]] | None = None,
) -> list[dict]:
    """Read CPU Red-Team panel receipts and mark stale any row whose generation/evidence moved."""
    rd = Path(run_dir).resolve(strict=True)
    ledger_path = rd / PANEL_LEDGER
    if not ledger_path.is_file():
        return []
    events = EventStore(rd / "events.jsonl").read_all()
    current_gen = run_generation_token(events)
    state = fold(events)
    current_rev = evidence_revision(state)

    rows = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    dep_map = {k: list(v) for k, v in (dependencies or {}).items()}
    for row in rows:
        pid = f"panel:{row['panel_id']}"
        dep_map[pid] = sorted(set(dep_map.get(pid, [])) | set(row.get("evidence_refs") or []))
    withdrawals = invalidated(events, dep_map)

    projected = []
    for row in rows:
        pid = f"panel:{row['panel_id']}"
        lineage_stale = pid in withdrawals or any(ref in withdrawals for ref in row.get("evidence_refs") or [])
        gen_changed = (row.get("generation") != current_gen or row.get("evidence_revision") != current_rev)
        is_stale = lineage_stale or gen_changed
        status = withdrawals.get(pid, "STALE") if lineage_stale else ("STALE" if gen_changed else "CURRENT")
        projected.append({
            **row,
            "status": status,
            "stale": is_stale,
            "nomination_usable": (not is_stale) and row.get("nominated_next_step") is not None,
        })
    return projected


__all__ = [
    "PANEL_LEDGER",
    "RulepackValidationError",
    "project_cpu_panel_receipts",
    "record_cpu_panel_receipt",
    "run_rulepack_negative_selftests",
    "validate_report_against_rulepack",
    "validate_rulepack",
]
