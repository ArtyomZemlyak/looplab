"""Domain-neutral versioned Rulepack plugin contract and external CPU Red-Team panel receipts.

Provides two tightly integrated governance capabilities without hardcoding project-specific skills:
1. Versioned Reporting Rulepacks (``validate_rulepack``, ``run_rulepack_negative_selftests``,
   ``validate_report_against_rulepack``, ``resolve_rulepack_for_run``): normalizes canonical
   ``body_markdown`` alongside auxiliary report fields, decodes PNG attachments within strict size
   and pixel bounds, requires explicit cohort/protocol identity on every comparison-table row, and
   verifies live ``Invalidation Ledger`` lineage before permitting report export.
2. External CPU Red-Team Panel Receipts (``record_cpu_panel_receipt``,
   ``project_cpu_panel_receipts``, ``evaluate_cpu_panel_trigger``): enforces distinct auditor and
   arbiter identities, verifies that all ``evidence_refs`` exist and remain unrevoked in the run,
   checks payload digest idempotency on ``panel_id``, exposes deterministic event/schedule triggers,
   and guarantees ``gpu_launch_granted=False`` and ``skills_mutated=False``.
"""
from __future__ import annotations

import hmac
import hashlib
import json
import math
import re
import struct
import tempfile
import time
import zlib
from io import BytesIO
from pathlib import Path

from looplab.core.atomicio import append_jsonl_bytes_locked
from looplab.core.errors import ConfigRefusal
from looplab.core.gate_contract import canonical_digest
from looplab.core.jsonutil import canonical_json_digest
from looplab.core.node_evidence import read_bounded_regular_file
from looplab.core.redact import bounded_redacted_tree
from looplab.core.run_ref import run_address
from looplab.events.eventstore import Event, EventStore, interprocess_lock
from looplab.events.invalidation import invalidated, node_evidence, validate_publication
from looplab.events.replay import fold
from looplab.events.run_generation import run_generation_token
from looplab.harness.obligations import evidence_revision

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
PANEL_LEDGER = "cpu_panel_receipts.jsonl"
_MAX_PNG_BYTES = 32 * 1024 * 1024
_MAX_PNG_DIM = 16384
_MAX_PNG_PIXELS = 64_000_000


class RulepackValidationError(ConfigRefusal):
    """Raised when a Rulepack definition, its negative self-tests, or a checked report fails."""

    def __init__(self, code: str, message: str, *, defects: list[dict] | None = None):
        self.code = code
        self.defects = list(defects or [])
        super().__init__(message)


def _make_tiny_valid_png_bytes() -> bytes:
    """Construct a minimal, spec-compliant 1x1 RGB PNG (IHDR + zlib IDAT + IEND with valid CRCs)."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    raw_scanline = b"\x00\x10\x20\x30"  # filter=0, R=16, G=32, B=48
    idat = zlib.compress(raw_scanline)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _verify_png_file(path: Path) -> bool:
    """Verify that `path` is a genuinely decodable, bounded PNG image (never signature-only)."""
    raw = read_bounded_regular_file(path, _MAX_PNG_BYTES + 1)
    return raw is not None and _verify_png_bytes(raw)


def _verify_png_bytes(raw: bytes, *, required_dpi: int | None = None) -> bool:
    if len(raw) > _MAX_PNG_BYTES or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return False

    # Structural chunk + CRC + IDAT decompression check first (works even without Pillow).
    pos = 8
    seen_ihdr = False
    seen_iend = False
    idat_parts: list[bytes] = []
    width = height = 0
    while pos < len(raw):
        if pos + 8 > len(raw):
            return False
        length = struct.unpack(">I", raw[pos:pos + 4])[0]
        ctype = raw[pos + 4:pos + 8]
        pos += 8
        if pos + length + 4 > len(raw):
            return False
        cdata = raw[pos:pos + length]
        expected_crc = struct.unpack(">I", raw[pos + length:pos + length + 4])[0]
        pos += length + 4
        if (zlib.crc32(ctype + cdata) & 0xFFFFFFFF) != expected_crc:
            return False
        if not seen_ihdr and ctype != b"IHDR":
            return False
        if ctype == b"IHDR":
            if seen_ihdr or length != 13:
                return False
            width, height = struct.unpack(">II", cdata[:8])
            if width <= 0 or height <= 0 or width > _MAX_PNG_DIM or height > _MAX_PNG_DIM:
                return False
            if width * height > _MAX_PNG_PIXELS:
                return False
            seen_ihdr = True
        elif ctype == b"IDAT":
            if not seen_ihdr:
                return False
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            if not seen_ihdr or length != 0 or pos != len(raw):
                return False
            seen_iend = True
            break
    if not (seen_ihdr and seen_iend and idat_parts):
        return False
    try:
        max_raw_len = width * height * 8 + height * 4
        dobj = zlib.decompressobj()
        decompressed = dobj.decompress(b"".join(idat_parts), max_raw_len + 1)
        if (not decompressed or len(decompressed) > max_raw_len or not dobj.eof
                or dobj.unconsumed_tail or dobj.unused_data):
            return False
    except zlib.error:
        return False

    try:
        from PIL import Image
    except ImportError:
        return required_dpi is None

    try:
        with Image.open(BytesIO(raw), formats=["PNG"]) as img:
            if img.format != "PNG":
                return False
            w, h = img.size
            if w <= 0 or h <= 0 or w > _MAX_PNG_DIM or h > _MAX_PNG_DIM or w * h > _MAX_PNG_PIXELS:
                return False
            dpi = img.info.get("dpi")
            if required_dpi is not None and (not dpi or any(
                    abs(value - required_dpi) > 0.1 for value in dpi)):
                return False
            img.verify()
        with Image.open(BytesIO(raw), formats=["PNG"]) as img2:
            img2.load()
    except (
        OSError,
        SyntaxError,
        ValueError,
        TypeError,
        LookupError,
        RuntimeError,
        EOFError,
        zlib.error,
        struct.error,
        Image.DecompressionBombError,
    ):
        return False
    return True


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


def _extract_report_prose(report: dict) -> tuple[str, str]:
    """Normalize `body_markdown` (primary export contract) plus `body`/`markdown` and summary fields."""
    primary_candidates = [
        str(report[k])
        for k in ("body_markdown", "body", "markdown")
        if isinstance(report.get(k), str) and report[k]
    ]
    # Deduplicate identical aliases while preserving order.
    dedup_primary: list[str] = []
    for part in primary_candidates:
        if part not in dedup_primary:
            dedup_primary.append(part)
    primary_body = "\n".join(dedup_primary)

    aux: list[str] = []
    for key in ("headline", "summary", "verdict", "champion_summary"):
        val = report.get(key)
        if isinstance(val, str) and val:
            aux.append(val)
    for list_key in ("what_worked", "what_didnt", "learnings", "next_directions", "caveats"):
        items = report.get(list_key)
        if isinstance(items, list):
            aux.extend(str(x) for x in items if isinstance(x, str) and x)

    combined = "\n".join(part for part in [primary_body, *aux] if part)
    return primary_body, combined


def _known_run_evidence(
    run_dir: Path | None,
    events: list,
    state,
    available_evidence: set[str] | None = None,
) -> set[str]:
    known = set(available_evidence or ())
    if state is not None:
        for node in state.evaluated_nodes():
            ev_id = node_evidence(node.id, node.attempt)
            if ev_id not in state.invalidated_evidence:
                known.add(ev_id)
    for ev in events:
        if getattr(ev, "type", None) == "report_generated" and type(getattr(ev, "seq", None)) is int:
            known.add(f"report:{ev.seq}")
    if run_dir is not None:
        rd = Path(run_dir)
        imp_dir = rd / "imported-attempts"
        if imp_dir.is_dir() and not imp_dir.is_symlink():
            for p in imp_dir.glob("*.json"):
                try:
                    if p.is_file() and not p.is_symlink():
                        data = json.loads(p.read_text(encoding="utf-8"))
                        if isinstance(data, dict) and isinstance(data.get("attempt_id"), str):
                            known.add(f"import:{data['attempt_id']}")
                except (OSError, ValueError):
                    continue
        att_dir = rd / "attempts"
        if att_dir.is_dir() and not att_dir.is_symlink():
            for p in att_dir.glob("*.json"):
                try:
                    if p.is_file() and not p.is_symlink():
                        data = json.loads(p.read_text(encoding="utf-8"))
                        if isinstance(data, dict) and data.get("trust") == "external_observed":
                            known.add(f"wrap:{data.get('name', rd.name)}:{p.stem}")
                except (OSError, ValueError):
                    continue
    return known


def _parse_gfm_cohort_tables(markdown_text: str) -> list[dict]:
    """Extract GFM pipe tables that declare a cohort_id or protocol_digest column."""
    tables: list[dict] = []
    lines = markdown_text.splitlines()
    idx = 0
    t_num = 0
    while idx + 1 < len(lines):
        hdr = lines[idx].strip()
        sep = lines[idx + 1].strip()
        if "|" in hdr and "|" in sep and re.fullmatch(r"\|?[\s:\-\|]+\|?", sep) and "-" in sep:
            headers = [c.strip().lower() for c in hdr.strip("|").split("|")]
            if any(h in ("cohort_id", "protocol_digest") for h in headers):
                rows: list[dict] = []
                idx += 2
                while idx < len(lines) and "|" in lines[idx].strip():
                    cells = [c.strip() for c in lines[idx].strip().strip("|").split("|")]
                    row_dict = {
                        headers[col]: (cells[col] if col < len(cells) else "")
                        for col in range(len(headers))
                    }
                    rows.append(row_dict)
                    idx += 1
                if rows:
                    tables.append({"table_id": f"gfm_table_{t_num}", "rows": rows})
                    t_num += 1
                continue
        idx += 1
    return tables


def _inspect_report_defects(
    report: dict,
    *,
    rulepack: dict,
    workspace: Path | None,
    run_dir: Path | None = None,
    events: list,
    state,
    extra_dependencies: dict[str, list[str]] | None = None,
    available_evidence: set[str] | None = None,
) -> list[dict]:
    rules = rulepack["report_rules"]
    defects: list[dict] = []
    _primary_body, full_prose = _extract_report_prose(report)
    if len(full_prose.encode("utf-8")) > rules["max_body_bytes"]:
        defects.append({
            "code": "size_budget_exceeded",
            "detail": f"report prose exceeds {rules['max_body_bytes']} bytes",
        })

    for pattern in rules["forbidden_patterns"]:
        if re.search(pattern, full_prose):
            defects.append({"code": "forbidden_pattern_matched", "pattern": pattern})

    if rules["require_resolvable_links"]:
        root = Path(workspace).resolve() if workspace is not None else None
        for target in _MD_LINK_RE.findall(full_prose):
            clean = target.strip().split("#", 1)[0].strip()
            if not clean or clean.startswith(("http://", "https://", "mailto:", "conversation://", "/api/")):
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
                if resolved.suffix.lower() == ".png" and not _verify_png_file(resolved):
                    defects.append({"code": "corrupt_media_attachment", "target": clean})
            except (OSError, ValueError):
                defects.append({"code": "broken_link", "target": clean})

    if rules["require_uniform_cohort_per_table"]:
        tables = report.get("comparison_tables")
        if tables is None:
            tables = _parse_gfm_cohort_tables(full_prose)
        if not isinstance(tables, list):
            defects.append({"code": "invalid_comparison_tables", "detail": "comparison_tables must be a list"})
        else:
            for idx, table in enumerate(tables):
                if not isinstance(table, dict):
                    defects.append({"code": "invalid_comparison_tables", "detail": f"table {idx} must be an object"})
                    continue
                table_id = table.get("table_id", f"table_{idx}")
                rows = table.get("rows")
                if not isinstance(rows, list) or not rows:
                    defects.append({"code": "invalid_comparison_tables", "table_id": table_id})
                    continue
                cohorts: set[str] = set()
                for r_idx, row in enumerate(rows):
                    if not isinstance(row, dict):
                        defects.append({"code": "missing_row_cohort", "table_id": table_id, "row_index": r_idx})
                        continue
                    cid = str(row.get("cohort_id") or row.get("protocol_digest") or "").strip()
                    if not cid:
                        defects.append({"code": "missing_row_cohort", "table_id": table_id, "row_index": r_idx})
                    else:
                        cohorts.add(cid)
                if len(cohorts) > 1:
                    defects.append({
                        "code": "cohort_mixing",
                        "table_id": table_id,
                        "cohorts": sorted(cohorts),
                    })

    if rules["require_synced_evidence"]:
        deps: dict[str, list[str]] = {
            k: list(v) for k, v in (extra_dependencies or {}).items()
        }
        known_evidence = _known_run_evidence(run_dir, events, state, available_evidence)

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
                {"body_markdown": "See [missing chart](figures/nonexistent.png)."},
                rulepack=rulepack, workspace=ws, events=[], state=None,
            )
            if not any(d["code"] == "broken_link" for d in d_link):
                raise RulepackValidationError("selftest_failed", "rulepack failed broken_link negative self-test")
            checks_run.append("broken_link")

            # Truncated PNG carrying valid 8-byte PNG signature must still be rejected!
            bad_png = ws / "corrupt.png"
            bad_png.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR-truncated-corrupt")
            d_media = _inspect_report_defects(
                {"body_markdown": "Chart: [corrupt](corrupt.png)"},
                rulepack=rulepack, workspace=ws, events=[], state=None,
            )
            if not any(d["code"] == "corrupt_media_attachment" for d in d_media):
                raise RulepackValidationError("selftest_failed", "rulepack failed corrupt_media negative self-test")
            checks_run.append("corrupt_media_attachment")

        if rules["require_uniform_cohort_per_table"]:
            d_cohort = _inspect_report_defects(
                {"body_markdown": "ok", "comparison_tables": [{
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
            d_missing_cohort = _inspect_report_defects(
                {"body_markdown": "ok", "comparison_tables": [{
                    "table_id": "partial",
                    "rows": [
                        {"arm": "A", "cohort_id": "cohort-strict-v1", "score": 0.25},
                        {"arm": "B", "score": 0.41},
                    ],
                }]},
                rulepack=rulepack, workspace=ws, events=[], state=None,
            )
            if not any(d["code"] == "missing_row_cohort" for d in d_missing_cohort):
                raise RulepackValidationError("selftest_failed", "rulepack failed missing_row_cohort negative self-test")
            checks_run.append("cohort_mixing")

        if rules["require_synced_evidence"]:
            d_revoked = _inspect_report_defects(
                {"report_id": "export:self", "body_markdown": "ok",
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
        run_dir=run_dir,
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


def _load_policy_source(spec: object, base_dir: Path) -> tuple[dict | None, dict[str, list[str]] | None]:
    if not isinstance(spec, dict):
        raise RulepackValidationError("rulepack_unavailable", "rulepack policy must be a JSON object")
    # Direct v1 Rulepack object
    if spec.get("version") == 1 and "rulepack_id" in spec and "report_rules" in spec:
        validated = validate_rulepack(spec)
        return validated, None

    required = bool(spec.get("required", True))
    extra_deps = spec.get("extra_dependencies")
    if extra_deps is not None and not isinstance(extra_deps, dict):
        raise RulepackValidationError("rulepack_unavailable", "extra_dependencies must be a mapping")
    expected_sha = spec.get("expected_sha256")
    if expected_sha is not None and (not isinstance(expected_sha, str) or not _HEX64.fullmatch(expected_sha)):
        raise RulepackValidationError("rulepack_unavailable", "expected_sha256 must be a 64-hex SHA-256")

    raw_pack = spec.get("rulepack")
    pack_path = spec.get("rulepack_path")
    if raw_pack is None and pack_path is not None:
        p = Path(str(pack_path))
        cand = p if p.is_absolute() else (base_dir / p)
        raw_bytes = read_bounded_regular_file(cand, 1024 * 1024 + 1)
        if raw_bytes is None or len(raw_bytes) > 1024 * 1024:
            if required or expected_sha is not None:
                raise RulepackValidationError(
                    "rulepack_unavailable", f"required rulepack file {pack_path!r} is missing or unreadable"
                )
            return None, extra_deps
        try:
            raw_pack = json.loads(raw_bytes)
        except ValueError as exc:
            raise RulepackValidationError(
                "rulepack_unavailable", f"rulepack file {pack_path!r} is invalid JSON"
            ) from exc

    if raw_pack is None:
        if required:
            raise RulepackValidationError("rulepack_unavailable", "mandatory rulepack is missing from policy")
        return None, extra_deps

    validated = validate_rulepack(raw_pack)
    if expected_sha is not None and validated["rulepack_sha256"] != expected_sha:
        raise RulepackValidationError(
            "rulepack_digest_mismatch",
            f"rulepack SHA-256 {validated['rulepack_sha256']} does not match pinned {expected_sha}",
        )
    return validated, extra_deps


def resolve_rulepack_for_run(root: Path, rd: Path) -> dict:
    """Resolve owner-configured Rulepack policy for `rd` (run policy first, then project policy)."""
    root = Path(root)
    rd = Path(rd)
    for fname in ("rulepack_policy.json", "rulepack.json"):
        run_policy_path = rd / fname
        if run_policy_path.exists() or run_policy_path.is_symlink():
            raw = read_bounded_regular_file(run_policy_path, 1024 * 1024 + 1)
            if raw is None or len(raw) > 1024 * 1024:
                raise RulepackValidationError(
                    "rulepack_unavailable", f"run rulepack policy {fname} is unreadable or symlinked"
                )
            try:
                spec = json.loads(raw)
            except ValueError as exc:
                raise RulepackValidationError("rulepack_unavailable", f"corrupt {fname}") from exc
            pack, deps = _load_policy_source(spec, rd)
            if pack is None:
                return {"state": "unconfigured", "source": "run_policy", "extra_dependencies": deps}
            return {
                "state": "enforced",
                "source": "run_policy",
                "rulepack": pack,
                "extra_dependencies": deps,
            }

    proj_path = root / "projects.json"
    if proj_path.exists():
        raw_proj = read_bounded_regular_file(proj_path, 1024 * 1024 + 1)
        if raw_proj is not None and len(raw_proj) <= 1024 * 1024:
            try:
                pdata = json.loads(raw_proj)
            except ValueError:
                pdata = None
            if isinstance(pdata, dict):
                try:
                    addr = run_address(root, rd)
                except ValueError:
                    addr = rd.name
                pid = (pdata.get("assignments") or {}).get(addr) if isinstance(pdata.get("assignments"), dict) else None
                if isinstance(pid, str):
                    proj = next(
                        (p for p in (pdata.get("projects") or []) if isinstance(p, dict) and p.get("id") == pid),
                        None,
                    )
                    if isinstance(proj, dict):
                        pspec = proj.get("rulepack_policy") if "rulepack_policy" in proj else proj.get("rulepack")
                        if pspec is not None:
                            pack, deps = _load_policy_source(pspec, root)
                            if pack is None:
                                return {
                                    "state": "unconfigured",
                                    "source": "project_policy",
                                    "project_id": pid,
                                    "extra_dependencies": deps,
                                }
                            return {
                                "state": "enforced",
                                "source": "project_policy",
                                "project_id": pid,
                                "rulepack": pack,
                                "extra_dependencies": deps,
                            }

    return {"state": "unconfigured", "source": None, "rulepack": None, "extra_dependencies": None}


def _validate_panel_identities(
    rd: Path,
    auditor_findings: list[dict],
    arbiter_verdict: dict,
) -> tuple[list[str], str]:
    auditor_ids: list[str] = []
    for idx, finding in enumerate(auditor_findings):
        if not isinstance(finding, dict):
            raise RulepackValidationError("panel_invalid", f"auditor_findings[{idx}] must be an object")
        aid = finding.get("auditor_id")
        role = finding.get("role", "cpu_auditor")
        text = str(finding.get("finding") or "").strip()
        if not isinstance(aid, str) or not _ID_RE.fullmatch(aid) or role != "cpu_auditor" or not text:
            raise RulepackValidationError(
                "panel_identity_invalid",
                "each auditor_findings item requires distinct valid auditor_id, role='cpu_auditor', and finding",
            )
        if aid in auditor_ids:
            raise RulepackValidationError(
                "panel_identity_invalid", f"duplicate auditor_id {aid!r} in auditor_findings"
            )
        auditor_ids.append(aid)

    arbiter_id = arbiter_verdict.get("arbiter_id")
    if not isinstance(arbiter_id, str) or not _ID_RE.fullmatch(arbiter_id):
        raise RulepackValidationError(
            "panel_identity_invalid", "arbiter_verdict requires a valid arbiter_id"
        )
    if arbiter_id in auditor_ids:
        raise RulepackValidationError(
            "panel_identity_invalid",
            f"arbiter_id {arbiter_id!r} must be independent of auditor_ids",
        )

    policy_path = rd / "panel_policy.json"
    if policy_path.is_file():
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        min_auditors = int(policy.get("min_auditors", 1))
        if len(auditor_ids) < min_auditors:
            raise RulepackValidationError(
                "panel_identity_invalid", f"panel policy requires at least {min_auditors} distinct auditors"
            )
        keys = policy.get("principal_keys")
        if isinstance(keys, dict):
            for finding in auditor_findings:
                aid = finding["auditor_id"]
                secret = keys.get(aid)
                sig = str(finding.get("signature") or "")
                body_digest = canonical_digest({k: v for k, v in finding.items() if k != "signature"})
                expected = (
                    hmac.new(str(secret).encode("utf-8"), body_digest.encode("utf-8"), hashlib.sha256).hexdigest()
                    if secret else ""
                )
                if not expected or not hmac.compare_digest(expected, sig):
                    raise RulepackValidationError(
                        "panel_signature_invalid", f"invalid signature for auditor {aid!r}"
                    )
            arb_secret = keys.get(arbiter_id)
            arb_sig = str(arbiter_verdict.get("signature") or "")
            arb_digest = canonical_digest({k: v for k, v in arbiter_verdict.items() if k != "signature"})
            arb_expected = (
                hmac.new(str(arb_secret).encode("utf-8"), arb_digest.encode("utf-8"), hashlib.sha256).hexdigest()
                if arb_secret else ""
            )
            if not arb_expected or not hmac.compare_digest(arb_expected, arb_sig):
                raise RulepackValidationError(
                    "panel_signature_invalid", f"invalid signature for arbiter {arbiter_id!r}"
                )
    return auditor_ids, arbiter_id


def validate_wave_manifest(manifest: dict, *, expected_snapshot_sha256: str,
                           trusted_keys: dict[str, bytes] | None = None) -> dict:
    """Validate a version-1 CPU wave and return its digest and verification status.

    Participants declare their role, principal/session identities and isolation flags.
    Optional min_model_families (at least two) applies to auditors. Contradictions
    name their auditor_ids, and resolutions name the contradiction_id, arbiter_id,
    decision and evidence_refs. The validator checks reference shape and coverage.
    When keys are configured, every participant signs the canonical JSON digest of
    the entire manifest excluding the top-level signatures map (HMAC-SHA256).
    Unsigned validation attests structural consistency only.
    """
    def refuse(message):
        raise RulepackValidationError("wave_manifest_invalid", message)

    def identifier(value):
        return isinstance(value, str) and _ID_RE.fullmatch(value) is not None

    if (not isinstance(manifest, dict) or type(manifest.get("version")) is not int
            or manifest["version"] != 1):
        refuse("expected a version-1 wave manifest")
    if (not isinstance(expected_snapshot_sha256, str)
            or not _HEX64.fullmatch(expected_snapshot_sha256)
            or manifest.get("snapshot_sha256") != expected_snapshot_sha256):
        refuse("wave snapshot_sha256 must match the expected digest")
    participants = manifest.get("participants")
    if not isinstance(participants, list) or not participants:
        refuse("participants must be a non-empty list")
    principals, sessions, auditors, arbiters, families = set(), set(), set(), set(), set()
    for participant in participants:
        if not isinstance(participant, dict):
            refuse("each participant must be an object")
        principal, session = participant.get("principal_id"), participant.get("session_id")
        if not identifier(principal) or principal in principals:
            refuse("principal_id must be valid and unique across the wave")
        if not identifier(session) or session in sessions:
            refuse("session_id must be valid and unique across the wave")
        principals.add(principal)
        sessions.add(session)
        if participant.get("snapshot_sha256") != expected_snapshot_sha256:
            refuse("participant snapshot_sha256 differs from the wave snapshot")
        if (participant.get("cuda_visible_devices") != "" or participant.get("gpu_requested") is not False
                or participant.get("live_workspace_mutated") is not False
                or participant.get("meter_truncated") is not False):
            refuse("participant requires an empty CUDA mask, zero GPU requests, "
                   "an unchanged live workspace and a complete meter stream")
        role = participant.get("role")
        has_family = "model_family" in participant
        family = participant.get("model_family")
        if has_family and not identifier(family):
            refuse("model_family must be a valid identifier when present")
        if role == "arbiter":
            arbiters.add(principal)
        elif role == "auditor":
            auditors.add(principal)
            if "min_model_families" in manifest and not identifier(family):
                refuse("declared diversity requires a model_family for every auditor")
            if identifier(family):
                families.add(family.casefold())
        else:
            refuse("participant role must be auditor or arbiter")
    if not auditors or len(arbiters) != 1:
        refuse("expected at least one auditor and exactly one independent arbiter")
    if "min_model_families" in manifest:
        minimum = manifest["min_model_families"]
        if type(minimum) is not int or minimum < 2 or len(families) < minimum:
            refuse("declared auditor model-family diversity was not met")

    contradictions, resolutions = manifest.get("contradictions"), manifest.get("resolutions")
    if not isinstance(contradictions, list) or not isinstance(resolutions, list):
        refuse("contradictions and resolutions must be explicit lists")
    unresolved = set()
    for contradiction in contradictions:
        if not isinstance(contradiction, dict):
            refuse("each contradiction must be an object")
        key, sources = contradiction.get("contradiction_id"), contradiction.get("auditor_ids")
        if not identifier(key) or key in unresolved:
            refuse("contradiction_id must be valid and unique")
        if (not isinstance(sources, list) or len(sources) < 2
                or any(not identifier(source) or source not in auditors for source in sources)
                or len(set(sources)) != len(sources)):
            refuse("a contradiction must cite at least two distinct wave auditors")
        unresolved.add(key)
    for resolution in resolutions:
        if not isinstance(resolution, dict):
            refuse("each resolution must be an object")
        key, arbiter = resolution.get("contradiction_id"), resolution.get("arbiter_id")
        decision, refs = resolution.get("decision"), resolution.get("evidence_refs")
        if (not identifier(key) or key not in unresolved or not identifier(arbiter)
                or arbiter not in arbiters or not isinstance(decision, str) or not decision.strip()
                or not isinstance(refs, list) or not refs
                or any(not isinstance(ref, str) or not ref.strip() for ref in refs)):
            refuse("each resolution must be unique, arbiter-authored and backed by evidence_refs")
        unresolved.remove(key)
    if unresolved:
        refuse("every declared contradiction requires an arbiter resolution")

    payload = {key: value for key, value in manifest.items() if key != "signatures"}
    manifest_sha256 = canonical_json_digest(payload)
    if not manifest_sha256:
        refuse("wave manifest must have a canonical JSON representation")
    has_signatures = "signatures" in manifest
    signatures = manifest.get("signatures")
    if has_signatures or trusted_keys is not None:
        if (not isinstance(signatures, dict) or signatures.keys() != principals
                or any(not isinstance(sig, str) or not _HEX64.fullmatch(sig)
                       for sig in signatures.values())):
            refuse("signatures must map every wave principal to a 64-hex digest")
    if trusted_keys is not None:
        if not isinstance(trusted_keys, dict):
            refuse("trusted_keys must map principals to signing keys")
        for principal in principals:
            secret, signature = trusted_keys.get(principal), signatures[principal]
            if (not isinstance(secret, bytes) or not secret
                    or not hmac.compare_digest(
                        signature, hmac.new(secret, manifest_sha256.encode("ascii"),
                                            hashlib.sha256).hexdigest())):
                refuse("wave signature is untrusted")
    return {"manifest_sha256": manifest_sha256, "signatures_verified": trusted_keys is not None}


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
    extra_dependencies: dict[str, list[str]] | None = None,
    available_evidence: set[str] | None = None,
    wave_manifest: dict | None = None,
    expected_snapshot_sha256: str | None = None,
    trusted_wave_keys: dict[str, bytes] | None = None,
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
    auditor_ids, arbiter_id = _validate_panel_identities(rd, auditor_findings, arbiter_verdict)

    wave_info = None
    wave_resolution_refs: set[str] = set()
    if wave_manifest is not None:
        if not isinstance(expected_snapshot_sha256, str):
            raise RulepackValidationError(
                "wave_manifest_invalid", "wave_manifest requires expected_snapshot_sha256"
            )
        wave_info = validate_wave_manifest(
            wave_manifest,
            expected_snapshot_sha256=expected_snapshot_sha256,
            trusted_keys=trusted_wave_keys,
        )
        wave_auditors = {
            p["principal_id"] for p in wave_manifest["participants"] if p["role"] == "auditor"
        }
        wave_arbiter = next(
            p["principal_id"] for p in wave_manifest["participants"] if p["role"] == "arbiter"
        )
        if wave_arbiter != arbiter_id or set(auditor_ids) != wave_auditors:
            raise RulepackValidationError(
                "wave_manifest_invalid",
                "panel auditor_findings and arbiter_verdict must match wave_manifest participants",
            )
        for res in wave_manifest["resolutions"]:
            wave_resolution_refs.update(ref.strip() for ref in res["evidence_refs"] if ref.strip())

    events = EventStore(rd / "events.jsonl").read_all()
    current_gen = run_generation_token(events)
    if not current_gen or current_gen != str(expected_generation).lower():
        raise RulepackValidationError("generation_mismatch",
                                      "CPU panel receipt expected_generation does not match current run")
    state = fold(events)
    ev_rev = evidence_revision(state)
    refs = sorted(
        {str(r).strip() for r in (evidence_refs or []) if str(r).strip()} | wave_resolution_refs
    )
    if not refs:
        raise RulepackValidationError(
            "panel_invalid", "CPU panel receipt requires non-empty evidence_refs bound to known evidence"
        )

    withdrawals = invalidated(events, extra_dependencies)
    for ref in refs:
        if ref in withdrawals:
            raise RulepackValidationError("cited_evidence_invalidated",
                                          f"CPU panel receipt cites already-invalidated evidence {ref!r}")

    known_evidence = _known_run_evidence(rd, events, state, available_evidence)
    merged_deps = {k: list(v) for k, v in (extra_dependencies or {}).items()}
    merged_deps[f"panel:{panel_id}"] = refs
    try:
        validate_publication(
            f"panel:{panel_id}",
            dependencies=merged_deps,
            evidence=known_evidence,
            events=events,
        )
    except ValueError as exc:
        msg = str(exc)
        code = "cited_evidence_invalidated" if ("INVALIDATED" in msg or "STALE" in msg) else "unsynchronized_evidence"
        raise RulepackValidationError(code, f"CPU panel evidence verification failed: {msg}") from exc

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

    sanitized_findings = bounded_redacted_tree(auditor_findings, [16384], [256])
    sanitized_verdict = bounded_redacted_tree(arbiter_verdict, [8192], [128])
    proposals = bounded_redacted_tree(skill_patch_proposals or [], [8192], [128])
    wave_fields = (
        {
            "wave_manifest_sha256": wave_info["manifest_sha256"],
            "wave_signatures_verified": wave_info["signatures_verified"],
        }
        if wave_info is not None
        else {}
    )
    request_digest = canonical_digest({
        "panel_id": panel_id,
        "rulepack_sha256": validated_pack["rulepack_sha256"],
        "run_uid": state.run_uid,
        "generation": current_gen,
        "evidence_revision": ev_rev,
        "evidence_refs": refs,
        "auditor_findings": sanitized_findings,
        "arbiter_verdict": sanitized_verdict,
        "nominated_next_step": nomination,
        "skill_patch_proposals": proposals,
        **wave_fields,
    })

    ledger_path = rd / PANEL_LEDGER
    with interprocess_lock(Path(str(ledger_path) + ".lock"), required=True):
        existing_lines = (
            [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            if ledger_path.is_file() else []
        )
        for row in existing_lines:
            if row.get("panel_id") == panel_id:
                if row.get("request_digest") != request_digest:
                    raise RulepackValidationError(
                        "panel_id_conflict",
                        f"panel_id {panel_id!r} already exists with a different payload",
                    )
                return {**row, "replayed": True}
        record = {
            "version": 1,
            "panel_id": panel_id,
            "request_digest": request_digest,
            "rulepack_id": validated_pack["rulepack_id"],
            "rulepack_version": validated_pack["rulepack_version"],
            "rulepack_sha256": validated_pack["rulepack_sha256"],
            "run_uid": state.run_uid,
            "generation": current_gen,
            "evidence_revision": ev_rev,
            "at_evaluated_count": len(state.evaluated_nodes()),
            "evidence_refs": refs,
            "auditor_findings": sanitized_findings,
            "arbiter_verdict": sanitized_verdict,
            "nominated_next_step": nomination,
            "skill_patch_proposals": proposals,
            **wave_fields,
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
    known_evidence = _known_run_evidence(rd, events, state)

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
        refs = list(row.get("evidence_refs") or [])
        missing_ref = any(ref not in known_evidence and ref not in dep_map for ref in refs)
        lineage_stale = pid in withdrawals or any(ref in withdrawals for ref in refs) or missing_ref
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


def evaluate_cpu_panel_trigger(
    run_dir: Path,
    *,
    cadence_nodes: int = 4,
    cadence_seconds: float = 8 * 3600.0,
    now: float | None = None,
) -> dict:
    """Evaluate event- and schedule-driven CPU Red-Team panel readiness without touching GPUs."""
    rd = Path(run_dir).resolve(strict=True)
    events = EventStore(rd / "events.jsonl").read_all()
    current_gen = run_generation_token(events)
    state = fold(events)
    current_rev = evidence_revision(state)
    evaluated_count = len(state.evaluated_nodes())
    now_ts = time.time() if now is None else float(now)

    projected = project_cpu_panel_receipts(rd)
    current_rows = [r for r in projected if r["status"] == "CURRENT"]
    last_row = projected[-1] if projected else None

    reasons: list[str] = []
    if evaluated_count > 0:
        if last_row is None:
            if evaluated_count >= max(1, cadence_nodes):
                reasons.append("initial_node_cadence_reached")
        else:
            if not current_rows and any(r["stale"] for r in projected):
                reasons.append("prior_panel_receipt_stale")
            prev_count = int(last_row.get("at_evaluated_count") or 0)
            if cadence_nodes > 0 and (evaluated_count - prev_count) >= cadence_nodes:
                reasons.append("node_cadence_due")
            if cadence_seconds > 0 and (now_ts - float(last_row.get("recorded_at") or 0.0)) >= cadence_seconds:
                reasons.append("schedule_window_due")
        if any(ev.type == "report_generated" for ev in events) and not current_rows:
            reasons.append("unpublished_or_uncovered_report")

    return {
        "due": bool(reasons),
        "reasons": reasons,
        "run_uid": state.run_uid,
        "current_generation": current_gen,
        "evidence_revision": current_rev,
        "evaluated_nodes": evaluated_count,
        "current_panel_id": current_rows[-1]["panel_id"] if current_rows else None,
        "gpu_launch_granted": False,
    }


__all__ = [
    "PANEL_LEDGER",
    "RulepackValidationError",
    "_make_tiny_valid_png_bytes",
    "evaluate_cpu_panel_trigger",
    "project_cpu_panel_receipts",
    "record_cpu_panel_receipt",
    "resolve_rulepack_for_run",
    "run_rulepack_negative_selftests",
    "validate_report_against_rulepack",
    "validate_rulepack",
    "validate_wave_manifest",
    "verify_reporting_v32_receipt",
]


def verify_reporting_v32_receipt(receipt: dict, *, manifest, rendered_body: bytes,
                                 trusted_keys: dict[str, bytes],
                                 diagram_bytes: dict[str, bytes],
                                 changes_architecture: bool) -> dict:
    """Verify an adapter's signed inspection of the exact rendered report bytes.

    The adapter enumerates every rendered fact, asserts complete numeric
    coverage, and reports structural checks. Rendering stays at the adapter.
    """
    def refuse(message):
        raise RulepackValidationError("reporting_v32_receipt_invalid", message)

    signer = receipt.get("signer")
    secret = trusted_keys.get(signer) if isinstance(signer, str) else None
    signature = receipt.get("signature")
    signed = {key: value for key, value in receipt.items() if key != "signature"}
    try:
        digest = canonical_json_digest(signed)
    except (TypeError, ValueError):
        refuse("invalid adapter payload")
    if (not secret or not isinstance(signature, str) or not _HEX64.fullmatch(signature)
            or not hmac.compare_digest(signature, hmac.new(
                secret, digest.encode("ascii"), hashlib.sha256).hexdigest())):
        refuse("adapter signature is untrusted")
    if (receipt.get("profile") != "3.2" or receipt.get("fact_manifest_sha256") != manifest.sha256
            or type(receipt.get("evidence_revision")) is not int
            or receipt["evidence_revision"] != manifest.evidence_revision
            or receipt.get("body_sha256") != hashlib.sha256(rendered_body).hexdigest()
            or receipt.get("changes_architecture") is not changes_architecture):
        refuse("adapter receipt is bound to different inputs")
    checks = receipt.get("checks")
    required = ("separate_problem_hypotheses_what_changed", "embedded_confirmations",
                "proven_problems", "complete_numeric_coverage", "no_bare_hashes_in_main_layer")
    if not isinstance(checks, dict) or any(checks.get(name) is not True for name in required):
        refuse("required report checks failed or are absent")
    try:
        exact_readings = canonical_json_digest(receipt.get("readings")) == canonical_json_digest(manifest.readings())
    except (TypeError, ValueError):
        exact_readings = False
    if not exact_readings:
        refuse("rendered facts differ in number, unit or applicability")
    diagrams = receipt.get("diagrams")
    if (not isinstance(diagrams, dict) or diagrams.keys() != diagram_bytes.keys()
            or (changes_architecture and not diagrams)):
        refuse("diagram inventory is missing or differs")
    for name, raw in diagram_bytes.items():
        if len(raw) > _MAX_PNG_BYTES or hashlib.sha256(raw).hexdigest() != diagrams[name]:
            refuse("diagram bytes differ from receipt")
        if not _verify_png_bytes(raw, required_dpi=300):
            refuse("diagram must be a decodable PNG with 300 DPI metadata")
    return {"signer": signer, "receipt_sha256": digest, "fact_manifest_sha256": manifest.sha256,
            "body_sha256": receipt["body_sha256"], "evidence_revision": manifest.evidence_revision}
