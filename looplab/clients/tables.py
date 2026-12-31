"""Human-readable ASCII table formatters for CLI `--table` / `--human` output."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import isfinite
from typing import Any

from looplab.protocol.dto import canonical_json
from looplab.runtime.compare import format_comparison_table, format_leaderboard_table


def _is_num(val: object) -> bool:
    return type(val) is int or (type(val) is float and isfinite(val))


def _fmt_duration(sec: object) -> str:
    if not _is_num(sec):
        return "—"
    s = max(0, int(float(sec)))
    h, rem = divmod(s, 3600)
    m, r = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{r:02d}"


def _render_grid(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    if not rows:
        return "(empty)"
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            if len(cell) > widths[idx]:
                widths[idx] = len(cell)
    lines = [
        "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)),
        "  ".join("-" * widths[i] for i in range(len(headers))),
    ]
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))
    return "\n".join(lines)


def _format_reporting_debt_section(debt: Mapping[str, Any] | None) -> str | None:
    if not isinstance(debt, Mapping) or not debt:
        return None
    has_debt = bool(debt.get("has_debt"))
    report_stale = bool(debt.get("report_stale"))
    by_study = debt.get("by_study") if isinstance(debt.get("by_study"), Mapping) else {}
    by_target = debt.get("by_target") if isinstance(debt.get("by_target"), Mapping) else {}
    if not by_study and not by_target and not has_debt and not report_stale and debt.get("last_published_at_utc") is None:
        return None
    rows: list[list[str]] = []
    if by_study:
        for sid, info in sorted(by_study.items()):
            if not isinstance(info, Mapping):
                continue
            study_targets = info.get("by_target") if isinstance(info.get("by_target"), Mapping) else {}
            if len(study_targets) > 1:
                for tref, tinfo in study_targets.items():
                    if not isinstance(tinfo, Mapping):
                        continue
                    age = tinfo.get("report_age_hours")
                    max_h = tinfo.get("max_silence_hours")
                    age_txt = f"{float(age):.2f}h" if _is_num(age) else "—"
                    if _is_num(max_h):
                        age_txt = f"{age_txt}/{float(max_h):.1f}h"
                    rows.append([
                        str(sid)[:24],
                        str(tinfo.get("status") or "FRESH"),
                        str(tinfo.get("pending_obligations_count") or 0),
                        str(tinfo.get("pending_admitted_count") or 0),
                        str(tinfo.get("pending_settled_count") or 0),
                        str(tinfo.get("last_published_at_utc") or "never")[:20],
                        age_txt,
                        str(tref)[:28],
                    ])
            else:
                age = info.get("report_age_hours")
                max_h = info.get("max_silence_hours")
                age_txt = f"{float(age):.2f}h" if _is_num(age) else "—"
                if _is_num(max_h):
                    age_txt = f"{age_txt}/{float(max_h):.1f}h"
                rows.append([
                    str(sid)[:24],
                    str(info.get("status") or "FRESH"),
                    str(info.get("pending_obligations_count") or 0),
                    str(info.get("pending_admitted_count") or 0),
                    str(info.get("pending_settled_count") or 0),
                    str(info.get("last_published_at_utc") or "never")[:20],
                    age_txt,
                    str(info.get("target_ref") or "—")[:28],
                ])
    else:
        age = debt.get("report_age_hours", debt.get("age_h"))
        max_h = debt.get("max_silence_hours", debt.get("max_h"))
        age_txt = f"{float(age):.2f}h" if _is_num(age) else "—"
        if _is_num(max_h):
            age_txt = f"{age_txt}/{float(max_h):.1f}h"
        compact_targets = debt.get("targets") if isinstance(debt.get("targets"), Mapping) else {}
        t_label = (
            ", ".join(f"{k}:{v}" for k, v in compact_targets.items())[:28]
            if compact_targets
            else str(debt.get("target_ref") or "—")[:28]
        )
        rows.append([
            "—",
            str(debt.get("status") or ("REPORT_STALE" if report_stale else ("DEBT" if has_debt else "FRESH"))),
            str(debt.get("pending_obligations_count", debt.get("open", 0)) or 0),
            str(debt.get("pending_admitted_count", debt.get("admitted", 0)) or 0),
            str(debt.get("pending_settled_count", debt.get("settled", 0)) or 0),
            str(debt.get("last_published_at_utc") or "never")[:20],
            age_txt,
            t_label,
        ])
    cols = ["STUDY", "STATUS", "OPEN_OBS", "ADMITTED", "SETTLED", "LAST_PUBLISHED", "AGE/MAX", "TARGET"]
    lines = [
        "REPORTING DEBT",
        _render_grid(cols, rows),
    ]
    if report_stale:
        stale_t_rows = [
            (str(tref), tinfo)
            for tref, tinfo in by_target.items()
            if isinstance(tinfo, Mapping) and tinfo.get("report_stale")
        ]
        if stale_t_rows:
            for tref, tinfo in stale_t_rows:
                age_v = tinfo.get("report_age_hours")
                max_v = tinfo.get("max_silence_hours")
                age_disp = f"{float(age_v):.2f}h" if _is_num(age_v) else "overdue"
                max_disp = f"{float(max_v):.1f}h" if _is_num(max_v) else "threshold"
                lines.append(f"WARN: REPORT_STALE [{tref}] (age={age_disp} >= {max_disp})")
        else:
            age_v = debt.get("report_age_hours", debt.get("age_h"))
            max_v = debt.get("max_silence_hours", debt.get("max_h"))
            age_disp = f"{float(age_v):.2f}h" if _is_num(age_v) else "overdue"
            max_disp = f"{float(max_v):.1f}h" if _is_num(max_v) else "threshold"
            lines.append(f"WARN: REPORT_STALE (age={age_disp} >= {max_disp})")
    if debt.get("hint"):
        lines.append(f"HINT: {debt['hint']}")
    return "\n".join(lines)


def _format_reporting_debt_banner(debt: Mapping[str, Any] | None) -> str | None:
    if not isinstance(debt, Mapping):
        return None
    has_debt = bool(debt.get("has_debt"))
    report_stale = bool(debt.get("report_stale"))
    if not has_debt and not report_stale:
        return None
    tag = "REPORT_STALE" if report_stale else "REPORTING DEBT"
    parts = [
        f"open_obligations={int(debt.get('pending_obligations_count') or 0)}",
        f"admitted={int(debt.get('pending_admitted_count') or 0)}",
        f"settled={int(debt.get('pending_settled_count') or 0)}",
    ]
    age = debt.get("report_age_hours")
    max_h = debt.get("max_silence_hours")
    if _is_num(age):
        parts.append(f"age={float(age):.2f}h" + (f"/{float(max_h):.1f}h" if _is_num(max_h) else ""))
    active_targets = debt.get("active_targets")
    if isinstance(active_targets, Sequence) and not isinstance(active_targets, str) and len(active_targets) > 1:
        parts.append(f"targets={','.join(str(t) for t in active_targets)}")
    elif debt.get("target_ref"):
        parts.append(f"target={debt['target_ref']}")
    banner = f"{tag}: " + " | ".join(parts)
    if debt.get("hint"):
        banner += f"\n  -> {debt['hint']}"
    return banner


def format_report_status_table(body: Mapping[str, Any]) -> str:
    """Format `ll report status --table` into a clear reporting freshness table."""
    debt = body.get("reporting_debt") if isinstance(body.get("reporting_debt"), Mapping) else body
    section = _format_reporting_debt_section(debt)
    if section:
        return section
    return "REPORTING DEBT\nStatus: FRESH (no pending report_publication obligations)."


def _format_gate_layers_cell(gs: Mapping[str, Any] | None) -> str:
    if not isinstance(gs, Mapping) or not gs:
        return "—"
    st = str(gs.get("status") or "—")
    la_t = int(gs.get("layer_a_total") or 0)
    lb_t = int(gs.get("layer_b_total") or 0)
    if la_t > 0 and lb_t > 0:
        return f"{st} A:{gs.get('layer_a_passed', 0)}/{la_t} B:{gs.get('layer_b_passed', 0)}/{lb_t}"
    if la_t > 0:
        return f"{st} A:{gs.get('layer_a_passed', 0)}/{la_t}"
    if lb_t > 0:
        return f"{st} B:{gs.get('layer_b_passed', 0)}/{lb_t}"
    return st


def format_status_table(body: Mapping[str, Any]) -> str:
    """Format `ll status --table` into concise Studies, Active Stages, and Attempts tables."""
    if "studies" not in body and "study" in body:
        res = body.get("resources") if isinstance(body.get("resources"), Mapping) else {}
        sci = body.get("science") if isinstance(body.get("science"), Mapping) else {}
        gates_info = sci.get("gates") if isinstance(sci.get("gates"), Mapping) else None
        headers = ["STUDY", "STATE", "ATTEMPTS", "ACTIVE_SLOTS", "DEV_HOURS"]
        row = [
            str(body.get("study") or "—"),
            str(body.get("state") or "—"),
            str(sci.get("attempts") or 0),
            str(res.get("active_slots") or 0),
            f"{float(res.get('gpu_h_spent') or 0.0):.2f}h",
        ]
        if gates_info:
            headers.append("GATES")
            row.append(_format_gate_layers_cell(gates_info))
        out = "STUDY METER\n" + _render_grid(headers, [row])
        debt_sec = _format_reporting_debt_section(
            body.get("reporting_debt") if isinstance(body.get("reporting_debt"), Mapping) else None
        )
        if debt_sec:
            out += "\n\n" + debt_sec
        return out
    sections: list[str] = []
    studies = [r for r in (body.get("studies") or ()) if isinstance(r, Mapping)]
    all_attempts_raw = [r for r in (body.get("attempts") or ()) if isinstance(r, Mapping)]
    spent_by_study: dict[str, float] = {}
    for a_row in all_attempts_raw:
        a_sid = str(a_row.get("study_id") or "")
        a_hrs = a_row.get("device_hours_spent")
        if a_sid and _is_num(a_hrs) and float(a_hrs) > 0.0:
            spent_by_study[a_sid] = spent_by_study.get(a_sid, 0.0) + float(a_hrs)
    if studies:
        s_rows = []
        for s in studies:
            s_id = str(s.get("study_id") or "")
            dev_h = max(float(s.get("device_hours_spent", 0.0) or 0.0), spent_by_study.get(s_id, 0.0))
            s_rows.append([
                s_id or "—",
                str(s.get("state") or "—"),
                str(s.get("domain_id") or "—"),
                str(s.get("preset_id") or "—"),
                str(s.get("protocol_rev") or 1),
                f"{dev_h:.2f}h",
            ])
        sections.append("STUDIES\n" + _render_grid(["STUDY", "STATE", "DOMAIN", "PRESET", "REV", "DEV_HOURS"], s_rows))

    gpu_tel = body.get("gpu_telemetry")
    if isinstance(gpu_tel, Mapping) and isinstance(gpu_tel.get("devices"), Sequence) and gpu_tel["devices"]:
        g_rows = []
        for dev in gpu_tel["devices"]:
            if not isinstance(dev, Mapping):
                continue
            asg = dev.get("assigned") if isinstance(dev.get("assigned"), Mapping) else {}
            used = dev.get("vram_used_mib")
            if not _is_num(used):
                used = dev.get("mem_used_mib", dev.get("memory_used_mib"))
            tot = dev.get("vram_total_mib")
            if not _is_num(tot):
                tot = dev.get("mem_total_mib", dev.get("memory_total_mib", dev.get("memory_mib")))
            vram = (
                f"{float(used)/1024:.1f}/{float(tot)/1024:.1f} GiB"
                if _is_num(used) and _is_num(tot)
                else "—"
            )
            util = dev.get("sm_util_pct")
            if not _is_num(util):
                util = dev.get("util_gpu_pct", dev.get("utilization_gpu_pct", dev.get("utilization_pct")))
            g_rows.append([
                str(dev.get("id") or dev.get("index") or "?"),
                str(dev.get("name") or dev.get("model") or "—"),
                f"{util}%" if _is_num(util) else "—",
                vram,
                f"{asg.get('arm')}:{asg.get('stage_id')}" if asg.get("arm") else "IDLE",
            ])
        if g_rows:
            sections.append("ACCELERATORS\n" + _render_grid(["GPU", "MODEL", "SM%", "VRAM", "ASSIGNED"], g_rows))

    attempts = [r for r in all_attempts_raw if r.get("state") != "SUPERSEDED"]
    exps = {
        str(e["experiment_id"]): e
        for e in (body.get("experiments") or ())
        if isinstance(e, Mapping) and e.get("experiment_id")
    }
    active_stage_by_att: dict[str, str] = {}
    for st_row in body.get("stages") or ():
        if isinstance(st_row, Mapping) and st_row.get("state") in {"RUNNING", "STARTING", "GRANTED"}:
            active_stage_by_att[str(st_row.get("attempt_id") or "")] = str(st_row.get("stage_id") or "")
    if attempts:
        live_states = {"RUNNING", "STARTING", "UNKNOWN", "READY", "QUEUED"}
        live_atts = [a for a in attempts if a.get("state") in live_states]
        done_atts = [a for a in attempts if a.get("state") not in live_states]
        display_atts = live_atts + done_atts[-max(0, 30 - len(live_atts)):]
        has_gate_summary = any(
            isinstance(a.get("gate_summary"), Mapping) or isinstance(a.get("gate_evaluation"), Mapping)
            for a in display_atts[:30]
        )
        a_rows = []
        for att in display_atts[:30]:
            aid_str = str(att.get("attempt_id") or "")
            exp = exps.get(str(att.get("experiment_id") or ""), {})
            arm = str(att.get("arm_name") or exp.get("arm_name") or aid_str or "—")
            prog = att.get("progress") if isinstance(att.get("progress"), Mapping) else {}
            cur_stg = active_stage_by_att.get(aid_str)
            prog_stg = str(prog.get("stage_id")) if prog.get("stage_id") is not None else None
            stale_prog = cur_stg is not None and prog_stg is not None and prog_stg != cur_stg
            metrics = att.get("metrics") if isinstance(att.get("metrics"), Mapping) else {}
            is_live_att = att.get("state") in live_states
            if is_live_att and not stale_prog and _is_num(prog.get("step")) and _is_num(prog.get("total_steps")):
                prog_str = f"{prog['step']}/{prog['total_steps']}"
                if _is_num(prog.get("loss")):
                    prog_str += f" loss={float(prog['loss']):.4f}"
                if _is_num(prog.get("eta_s")):
                    prog_str += f" ETA={_fmt_duration(prog['eta_s'])}"
            elif is_live_att and cur_stg:
                prog_str = f"stage:{cur_stg}"
            else:
                ep = (exp.get("eval_contract") or {}).get("endpoint") if isinstance(exp, Mapping) else None
                if ep and _is_num(metrics.get(ep)):
                    ep_lbl = f"..{str(ep)[-18:]}" if len(str(ep)) > 20 else str(ep)
                    prog_str = f"{ep_lbl}={float(metrics[ep]):.4f}"
                elif metrics:
                    mk, mv = next(iter(sorted(metrics.items())))
                    mk_lbl = f"..{str(mk)[-18:]}" if len(str(mk)) > 20 else str(mk)
                    prog_str = f"{mk_lbl}={float(mv):.4f}" if isinstance(mv, float) else f"{mk_lbl}={mv}"
                elif _is_num(prog.get("step")) and _is_num(prog.get("total_steps")):
                    prog_str = f"{prog['step']}/{prog['total_steps']}"
                else:
                    prog_str = "—"
            a_row = [
                str(att.get("study_id") or "—"),
                arm[:32],
                str(att.get("state") or "—"),
                str(att.get("measurement_validity") or "—"),
                str(att.get("scientific_assessment") or "—"),
            ]
            if has_gate_summary:
                g_src = (
                    att.get("gate_summary")
                    if isinstance(att.get("gate_summary"), Mapping)
                    else (att.get("gate_evaluation") if isinstance(att.get("gate_evaluation"), Mapping) else None)
                )
                a_row.append(_format_gate_layers_cell(g_src))
            a_row.append(prog_str)
            a_rows.append(a_row)
        att_headers = ["STUDY", "ARM", "STATE", "VALIDITY", "VERDICT"]
        if has_gate_summary:
            att_headers.append("GATES")
        att_headers.append("PROGRESS / METRIC")
        sections.append(
            "ATTEMPTS\n" + _render_grid(att_headers, a_rows)
        )
    debt_sec = _format_reporting_debt_section(
        body.get("reporting_debt") if isinstance(body.get("reporting_debt"), Mapping) else None
    )
    if debt_sec:
        sections.append(debt_sec)
    return "\n\n".join(sections) if sections else "No studies recorded."


def format_doctor_table(body: Mapping[str, Any]) -> str:
    checks = [c for c in (body.get("checks") or ()) if isinstance(c, Mapping)]
    rows = []
    for chk in checks:
        ok_str = "PASS" if chk.get("ok") else "FAIL"
        name = str(chk.get("check") or "—")
        extra = {
            k: v for k, v in chk.items()
            if k not in {"check", "ok"} and v not in (None, [], {}, "")
        }
        detail = ", ".join(f"{k}={v}" for k, v in list(extra.items())[:4])
        rows.append([ok_str, name, detail[:88]])
    out = [f"LoopLab Doctor ({'HEALTHY' if body.get('ok') else 'ISSUES FOUND'}) — state={body.get('state_dir')}"]
    if rows:
        out.append(_render_grid(["STATUS", "CHECK", "DETAILS"], rows))
    for w in body.get("warnings") or ():
        out.append(f"WARN: {w}")
    for e in body.get("errors") or ():
        out.append(f"ERROR: {e}")
    return "\n".join(out)


def format_queue_table(body: Mapping[str, Any]) -> str:
    items = [r for r in (body.get("queue") or body.get("items") or ()) if isinstance(r, Mapping)]
    if not items:
        return "Queue is empty."
    rows = [
        [
            str(it.get("study_id") or "—"),
            str(it.get("arm_name") or it.get("attempt_id") or "—")[:32],
            str(it.get("state") or "—"),
            str(it.get("priority", 0)),
            "yes" if it.get("parked") else "no",
            str(it.get("active_stage") or "—"),
        ]
        for it in items
    ]
    return _render_grid(["STUDY", "ARM / ATTEMPT", "STATE", "PRIORITY", "PARKED", "STAGE"], rows)


def format_knowledge_table(body: Mapping[str, Any]) -> str:
    items = [r for r in (body.get("items") or ()) if isinstance(r, Mapping)]
    if not items:
        return "No matching knowledge records."
    rows = []
    for it in items:
        eid = str(it.get("entity_id") or it.get("problem_id") or it.get("lesson_id") or it.get("guard_id") or "—")
        kind = str(it.get("type_id") or it.get("guard_kind") or body.get("kind") or "—")
        summary = str(
            it.get("summary_text")
            or it.get("canonical_title")
            or it.get("resolution_criteria")
            or (it.get("payload", {}).get("resolution_criteria") if isinstance(it.get("payload"), Mapping) else "")
            or ""
        )
        rows.append([kind, eid[:32], summary[:92] or "—"])
    return _render_grid(["KIND", "ID", "SUMMARY"], rows)


def format_verdict_eval_table(body: Mapping[str, Any]) -> str:
    if body.get("schema") == "looplab.gate_batch_receipt/v1":
        header = (
            f"Batch Gate {body.get('gate_id')!r}: pending={body.get('total_pending', 0)}, "
            f"evaluated={body.get('evaluated_count', 0)}, recorded={body.get('recorded_count', 0)} "
            f"(pass={body.get('passed_count', 0)}, fail={body.get('failed_count', 0)}, "
            f"missing={body.get('missing_count', 0)})"
        )
        items = [r for r in (body.get("results") or ()) if isinstance(r, Mapping)]
        if not items:
            return header
        has_layers = any(int(r.get("layer_b_total") or 0) > 0 for r in items)
        rows = []
        for r in items:
            row = [
                str(r.get("study_id") or "—")[:20],
                str(r.get("attempt_id") or "—")[:24],
                str(r.get("arm_name") or "—")[:24],
                str(r.get("gate_status") or "—"),
            ]
            if has_layers:
                la_t = int(r.get("layer_a_total") or 0)
                lb_t = int(r.get("layer_b_total") or 0)
                row.append(f"{r.get('layer_a_passed', 0)}/{la_t}" if la_t > 0 else "—")
                row.append(f"{r.get('layer_b_passed', 0)}/{lb_t}" if lb_t > 0 else "—")
            row.extend([
                str(r.get("decision") or ("SKIPPED" if r.get("gate_status") == "MISSING" else "—")),
                "yes" if r.get("recorded_verdict") else "no",
            ])
            rows.append(row)
        headers = ["STUDY", "ATTEMPT", "ARM", "GATE"]
        if has_layers:
            headers.extend(["LAYER A", "LAYER B"])
        headers.extend(["DECISION", "RECORDED"])
        return header + "\n" + _render_grid(headers, rows)
    ge = body.get("gate_evaluation") if isinstance(body.get("gate_evaluation"), Mapping) else body
    la_t = int(ge.get("layer_a_total") or 0)
    lb_t = int(ge.get("layer_b_total") or 0)
    layer_txt = ""
    if lb_t > 0:
        layer_txt = (
            f" | Layer A={ge.get('layer_a_passed', 0)}/{la_t}, "
            f"Layer B={ge.get('layer_b_passed', 0)}/{lb_t}"
        )
    elif la_t > 0:
        layer_txt = f" | Layer A={ge.get('layer_a_passed', 0)}/{la_t}"
    header = (
        f"Gate {ge.get('gate_id')!r} on {body.get('attempt_id') or 'candidate'}: "
        f"{ge.get('status')}{layer_txt} (pass={ge.get('passed_count')}, fail={ge.get('failed_count')}, "
        f"missing={ge.get('missing_count')})"
    )
    clauses = [c for c in (ge.get("clauses") or ()) if isinstance(c, Mapping)]
    if not clauses:
        return header
    has_opt = any(c.get("required") is False for c in clauses)
    rows = []
    for c in clauses:
        row = [str(c.get("id") or "—")]
        if has_opt:
            row.append("req" if c.get("required", True) else "opt")
        row.extend([
            str(c.get("status") or "—"),
            str(c.get("predicate") or "—")[:56],
            str(c.get("reason") or "ok")[:48],
        ])
        rows.append(row)
    c_headers = ["CLAUSE", "TIER", "STATUS", "PREDICATE", "REASON"] if has_opt else ["CLAUSE", "STATUS", "PREDICATE", "REASON"]
    lines = [header, _render_grid(c_headers, rows)]
    if body.get("recorded_verdict"):
        lines.append(f"Recorded verdict: {body.get('decision')} (gate_receipt={str(body.get('gate_receipt_ref'))[:12]})")
    return "\n".join(lines)


def format_runs_table(body: Mapping[str, Any]) -> str:
    """Format `ll runs` unified compact active/recent attempts, DAG progress, and GPU telemetry table."""
    items = [r for r in (body.get("runs") or ()) if isinstance(r, Mapping)]
    debt_banner = _format_reporting_debt_banner(
        body.get("reporting_debt") if isinstance(body.get("reporting_debt"), Mapping) else None
    )
    if not items:
        return f"No matching runs.\n{debt_banner}" if debt_banner else "No matching runs."
    has_err = any(bool(r.get("error")) for r in items)
    headers = ["STUDY", "ATTEMPT", "ARM", "STATE", "DAG", "HOST / GPUS", "SM% / VRAM", "PROGRESS", "VALIDITY"]
    if has_err:
        headers.append("ERROR")
    rows: list[list[str]] = []
    stage_blocks: list[str] = []
    for item in items:
        raw_aid = str(item.get("attempt_id") or "—")
        aid_disp = f"{raw_aid[:6]}..{raw_aid[-8:]}" if len(raw_aid) > 16 else raw_aid
        row = [
            str(item.get("study_id") or "—")[:20],
            aid_disp,
            str(item.get("arm_name") or "—")[:24],
            str(item.get("state") or "—"),
            str(item.get("dag_summary") or "—")[:28],
            str(item.get("gpu_summary") or "—")[:22],
            str(item.get("telemetry_summary") or "—")[:22],
            str(item.get("progress_summary") or "—")[:56],
            str(item.get("measurement_validity") or "—"),
        ]
        if has_err:
            row.append(str(item.get("error") or "—")[:44])
        rows.append(row)
        raw_stages = item.get("stages")
        if isinstance(raw_stages, Sequence) and raw_stages:
            st_parts: list[str] = []
            for st in raw_stages:
                if not isinstance(st, Mapping):
                    continue
                opt_tag = "?" if st.get("optional") else ""
                dur_txt = f" {_fmt_duration(st.get('elapsed_s'))}" if _is_num(st.get("elapsed_s")) else ""
                st_parts.append(f"{st.get('stage_id')}{opt_tag}:{st.get('state')}{dur_txt}")
            if st_parts:
                stage_blocks.append(f"  [{item.get('arm_name') or aid_disp}] " + " -> ".join(st_parts))
    grid = _render_grid(headers, rows)
    if stage_blocks:
        grid = grid + "\nSTAGES\n" + "\n".join(stage_blocks)
    if debt_banner:
        grid = grid + "\n" + debt_banner
    return grid


def format_reply_table(verb: str, body: Mapping[str, Any]) -> str:
    """Dispatch human-readable `--table` rendering by verb, falling back to indented JSON."""
    if body.get("schema") == "looplab.runs/v1" or verb in {"runs", "ps"}:
        return format_runs_table(body)
    if body.get("schema") == "looplab.leaderboard/v1" or verb == "leaderboard":
        return format_leaderboard_table(body)
    if body.get("schema") == "looplab.comparison/v1" or verb == "compare":
        return format_comparison_table(body)
    if body.get("schema") == "looplab.reporting-status/v1":
        return format_report_status_table(body)
    if verb == "status":
        return format_status_table(body)
    if verb == "doctor":
        return format_doctor_table(body)
    if verb == "queue" and ("queue" in body or "items" in body):
        return format_queue_table(body)
    if verb == "knowledge" and "items" in body:
        return format_knowledge_table(body)
    if verb == "verdict" and (
        "gate_evaluation" in body
        or body.get("schema") in {"looplab.gate_receipt/v1", "looplab.gate_batch_receipt/v1"}
    ):
        return format_verdict_eval_table(body)
    return canonical_json(body).decode()


__all__ = [
    "format_doctor_table",
    "format_knowledge_table",
    "format_queue_table",
    "format_reply_table",
    "format_report_status_table",
    "format_runs_table",
    "format_status_table",
    "format_verdict_eval_table",
]
