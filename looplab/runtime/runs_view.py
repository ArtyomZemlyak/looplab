"""Unified server and CLI projection for active/recent runs, DAG stages, and accelerator telemetry."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import datetime, timezone
from math import isfinite
from typing import Any

from looplab.core.policy import compute_reporting_debt
from looplab.protocol import dto as d


def _is_num(val: object) -> bool:
    return type(val) is int or (type(val) is float and isfinite(val))


def _fmt_duration(sec: object) -> str:
    if not _is_num(sec):
        return "—"
    s = max(0, int(float(sec)))
    h, rem = divmod(s, 3600)
    m, r = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{r:02d}"


def _fmt_compact_elapsed(sec: float) -> str:
    s = max(0, int(round(sec)))
    if s < 60:
        return f"{s}s"
    h, rem = divmod(s, 3600)
    m, r = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m:02d}m"
    return f"{m}m{r:02d}s"


def _parse_iso_utc(raw_val: object) -> datetime | None:
    if isinstance(raw_val, datetime):
        return raw_val if raw_val.tzinfo is not None else raw_val.replace(tzinfo=timezone.utc)
    if not isinstance(raw_val, str) or not raw_val.strip():
        return None
    txt = raw_val.strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    with suppress(ValueError):
        dt = datetime.fromisoformat(txt)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return None


def collect_service_gpu_devices(service: Any) -> list[dict[str, Any]]:
    """Collect local + cached remote accelerator telemetry and index metadata without blocking on offline hosts."""
    devices: list[dict[str, Any]] = []
    compute = getattr(service, "compute", None)
    if compute is None:
        return devices
    local_enabled = bool(getattr(compute, "local_enabled", True))
    seen_ids: set[str] = set()
    if local_enabled:
        from looplab.adapters.compute.accelerators import GPUTelemetry

        with suppress(Exception):
            loc_snap = GPUTelemetry(ttl_s=10.0).snapshot()
            for d_item in loc_snap.get("devices") or ():
                if isinstance(d_item, Mapping):
                    row = {"host_id": "local", **dict(d_item)}
                    devices.append(row)
                    if row.get("id"):
                        seen_ids.add(str(row["id"]))
        local_res_fn = getattr(compute, "local_resources", None)
        if callable(local_res_fn):
            with suppress(Exception):
                for inv_row in local_res_fn(d.PoolRef("local")):
                    if isinstance(inv_row, Mapping) and inv_row.get("kind") == "accelerator":
                        rid = str(inv_row.get("id") or "")
                        if rid and rid not in seen_ids:
                            devices.append({
                                "id": rid,
                                "host_id": "local",
                                "gpu_index": inv_row.get("gpu_index"),
                                "model": inv_row.get("model"),
                            })
                            seen_ids.add(rid)
    list_cached = getattr(compute, "list_workers_cached", None)
    if callable(list_cached):
        with suppress(Exception):
            for w_info in list_cached():
                if not isinstance(w_info, Mapping):
                    continue
                wh = str(w_info.get("host_id") or "").strip()
                if not wh:
                    continue
                for gd in w_info.get("gpu_telemetry") or ():
                    if isinstance(gd, Mapping):
                        row = {"host_id": wh, **dict(gd)}
                        devices.append(row)
                        if row.get("id"):
                            seen_ids.add(str(row["id"]))
                res_host_fn = getattr(compute, "resources_for_host", None)
                if callable(res_host_fn):
                    with suppress(Exception):
                        for inv_row in res_host_fn(d.PoolRef("local"), wh):
                            if isinstance(inv_row, Mapping) and inv_row.get("kind") == "accelerator":
                                rid = str(inv_row.get("id") or "")
                                if rid and rid not in seen_ids:
                                    devices.append({
                                        "id": rid,
                                        "host_id": wh,
                                        "gpu_index": inv_row.get("gpu_index"),
                                        "model": inv_row.get("model"),
                                    })
                                    seen_ids.add(rid)
    return devices


def _index_telemetry_devices(telemetry_devices: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    dev_by_id: dict[str, Mapping[str, Any]] = {}
    for dev in telemetry_devices:
        if not isinstance(dev, Mapping):
            continue
        did = str(dev.get("id") or "").strip()
        hid = str(dev.get("host_id") or "local").strip() or "local"
        idx = dev.get("gpu_index", dev.get("index"))
        uid = str(dev.get("uuid") or "").strip()
        if not uid and ":GPU-" in did:
            uid = "GPU-" + did.split(":GPU-", 1)[1]
        if did:
            dev_by_id[did] = dev
            if hid != "local" and not did.startswith(f"{hid}:"):
                dev_by_id[f"{hid}:{did}"] = dev
            elif did.startswith(f"{hid}:"):
                dev_by_id.setdefault(did.removeprefix(f"{hid}:"), dev)
        if uid:
            if hid == "local":
                dev_by_id.setdefault(uid, dev)
                dev_by_id.setdefault(f"nvidia:{uid}", dev)
                dev_by_id.setdefault(f"local:nvidia:{uid}", dev)
            else:
                dev_by_id.setdefault(f"{hid}:{uid}", dev)
                dev_by_id.setdefault(f"{hid}:nvidia:{uid}", dev)
        if type(idx) is int:
            if hid == "local":
                dev_by_id.setdefault(f"nvidia:{idx}", dev)
                dev_by_id.setdefault(f"gpu:{idx}", dev)
                dev_by_id.setdefault(f"local:nvidia:{idx}", dev)
            else:
                dev_by_id.setdefault(f"{hid}:nvidia:{idx}", dev)
                dev_by_id.setdefault(f"{hid}:gpu:{idx}", dev)
    return dev_by_id


def _format_metric_kv(key: str, val: object) -> str:
    val_txt = f"{float(val):.4f}" if isinstance(val, float) else str(val)
    short_key = f"..{key[-18:]}" if len(key) > 20 else key
    return f"{short_key}={val_txt}"


def build_runs_payload(
    snapshot: object,
    *,
    telemetry_devices: Sequence[Mapping[str, Any]] = (),
    study_id: str | None = None,
    active_only: bool = False,
    failed_only: bool = False,
    show_all: bool = False,
    limit: int = 25,
    include_stages: bool = False,
    now_utc: datetime | None = None,
    reporting_config: Mapping[str, object] | None = None,
    external_publications: Sequence[Mapping[str, object]] = (),
) -> dict[str, Any]:
    """Build the canonical `looplab.runs/v1` payload shared by `GET /api/runs`, `ll runs`/`ll ps`, and MCP."""
    wire = d.to_wire(snapshot) if not isinstance(snapshot, Mapping) else snapshot
    if not isinstance(wire, Mapping):
        wire = {}
    ref_now = now_utc or datetime.now(timezone.utc)
    dev_by_id = _index_telemetry_devices(telemetry_devices)

    studies_by_id = {
        str(s["study_id"]): s for s in (wire.get("studies") or ()) if isinstance(s, Mapping) and s.get("study_id")
    }
    exps_by_id = {
        str(e["experiment_id"]): e
        for e in (wire.get("experiments") or ())
        if isinstance(e, Mapping) and e.get("experiment_id")
    }
    stages_by_att: dict[str, list[Mapping[str, Any]]] = {}
    for st in wire.get("stages") or ():
        if isinstance(st, Mapping) and st.get("attempt_id"):
            stages_by_att.setdefault(str(st["attempt_id"]), []).append(st)

    open_study_ids = {
        sid for sid, s in studies_by_id.items() if s.get("state") in {"OPEN", "DRAINING"}
    }
    active_att_states = {"RUNNING", "STARTING", "READY", "UNKNOWN", "QUEUED"}
    failed_att_states = {"FAILED", "CRASHED", "TIMED_OUT"}

    raw_attempts = [
        a for a in (wire.get("attempts") or ())
        if isinstance(a, Mapping)
        and a.get("attempt_kind") != "eval"
        and a.get("state") != "SUPERSEDED"
        and (study_id is None or a.get("study_id") == study_id)
    ]

    run_rows: list[dict[str, Any]] = []
    for att in raw_attempts:
        aid = str(att.get("attempt_id") or "")
        sid = str(att.get("study_id") or "")
        plan = att.get("plan") if isinstance(att.get("plan"), Mapping) else {}
        raw_state = str(att.get("state") or "UNKNOWN")
        state = "PARKED" if (raw_state == "READY" and plan.get("parked")) else raw_state
        is_active = raw_state in active_att_states and state != "PARKED"
        is_failed = raw_state in failed_att_states
        if active_only and not (is_active or state == "PARKED"):
            continue
        if failed_only and not is_failed:
            continue
        if not (active_only or failed_only or show_all or study_id):
            if open_study_ids and not is_active and sid not in open_study_ids:
                continue

        dedup_st: dict[str, Mapping[str, Any]] = {}
        st_order: list[str] = []
        for s_row in stages_by_att.get(aid, ()):
            st_id = str(s_row.get("stage_id") or "")
            if not st_id:
                continue
            if st_id not in dedup_st:
                st_order.append(st_id)
                dedup_st[st_id] = s_row
            elif int(s_row.get("run_no", 1) or 1) >= int(dedup_st[st_id].get("run_no", 1) or 1):
                dedup_st[st_id] = s_row
        ordered_stages = [dedup_st[k] for k in st_order]
        total_st = len(ordered_stages)
        done_st = sum(1 for s in ordered_stages if s.get("state") in {"SUCCEEDED", "REUSED"})
        reused_st = sum(1 for s in ordered_stages if s.get("state") == "REUSED")
        cur_stage = next(
            (s for s in ordered_stages if s.get("state") in {"RUNNING", "STARTING", "GRANTED", "EXITED"}),
            None,
        )
        fail_stage = next(
            (s for s in ordered_stages if s.get("state") in {"FAILED", "CRASHED", "TIMED_OUT"}),
            None,
        )
        cancel_stage = next(
            (s for s in ordered_stages if s.get("state") == "CANCELLED"),
            None,
        )
        if cur_stage is not None:
            dag_summary = f"{done_st}/{total_st} {cur_stage.get('stage_id')}:{cur_stage.get('state')}"
        elif fail_stage is not None:
            raw_ext = fail_stage.get("external_checkpoint")
            ext_f = raw_ext if isinstance(raw_ext, Mapping) else {}
            tag = "TIMEOUT" if ext_f.get("timed_out") else str(fail_stage.get("state"))
            dag_summary = f"{done_st}/{total_st} {fail_stage.get('stage_id')}:{tag}"
        elif state == "CANCELLED" or cancel_stage is not None:
            dag_summary = f"{done_st}/{total_st} CANCELLED"
        elif total_st > 0:
            reused_note = f" ({reused_st}R)" if reused_st > 0 else ""
            dag_summary = f"{done_st}/{total_st} ok{reused_note}"
        else:
            dag_summary = "—"

        focus_stage = cur_stage or fail_stage or (ordered_stages[-1] if ordered_stages else None)
        res_ids = list((focus_stage or {}).get("reserved_resource_ids") or ())
        accel_rids = [
            str(r) for r in res_ids
            if not str(r).startswith(("cpu:", "ram:")) and ":cpu:" not in str(r) and ":ram:" not in str(r)
        ]
        cpu_rids = [str(r) for r in res_ids if str(r).startswith("cpu:") or ":cpu:" in str(r)]
        host_name = "local"
        if cpu_rids and ":cpu:" in cpu_rids[0]:
            host_name = cpu_rids[0].split(":cpu:", 1)[0]
        gpu_labels: list[str] = []
        for rid in accel_rids:
            parts = rid.split(":")
            if len(parts) >= 3:
                host_name = parts[0]
            d_match = dev_by_id.get(rid)
            if d_match is None and len(parts) >= 3:
                d_match = dev_by_id.get(":".join(parts[1:]))
            idx_val = d_match.get("gpu_index", d_match.get("index")) if isinstance(d_match, Mapping) else None
            if type(idx_val) is int:
                gpu_labels.append(str(idx_val))
            else:
                tail = parts[-1]
                if tail.startswith("GPU-") and len(tail) > 10:
                    gpu_labels.append(tail[:8])
                else:
                    gpu_labels.append(tail)

        if accel_rids:
            if gpu_labels and all(lbl.isdigit() for lbl in gpu_labels):
                gpu_summary = f"{host_name}:GPU {','.join(gpu_labels)}"
            else:
                gpu_summary = f"{host_name}:{','.join(gpu_labels)}"
        elif focus_stage is not None and isinstance(focus_stage.get("spec"), Mapping):
            res_spec = focus_stage["spec"].get("resources") or {}
            req_g = int(res_spec.get("accelerator_count") or 0)
            req_c = int(res_spec.get("cpu_cores") or 1)
            req_h = res_spec.get("host_id") or (host_name if host_name != "local" else "")
            h_pref = f"{req_h}:" if req_h else ""
            gpu_summary = f"{h_pref}{req_g}xGPU (queued)" if req_g > 0 else f"{h_pref}0-GPU ({req_c}c)"
        else:
            gpu_summary = "—"

        sm_vals: list[float] = []
        vram_used: list[float] = []
        vram_tot: list[float] = []
        if cur_stage is not None and accel_rids:
            for rid in accel_rids:
                d_match = dev_by_id.get(rid)
                if d_match is None and rid.count(":") >= 2:
                    d_match = dev_by_id.get(rid.split(":", 1)[1])
                if d_match is None:
                    continue
                u_val = d_match.get("sm_util_pct", d_match.get("util_gpu_pct", d_match.get("utilization_gpu_pct")))
                if _is_num(u_val):
                    sm_vals.append(float(u_val))
                m_u = d_match.get("vram_used_mib", d_match.get("mem_used_mib", d_match.get("memory_used_mib")))
                m_t = d_match.get("vram_total_mib", d_match.get("mem_total_mib", d_match.get("memory_total_mib")))
                if _is_num(m_u):
                    vram_used.append(float(m_u))
                if _is_num(m_t):
                    vram_tot.append(float(m_t))
        if sm_vals or vram_used:
            sm_txt = f"{round(sum(sm_vals) / len(sm_vals))}%" if sm_vals else "—%"
            if vram_used and vram_tot:
                vr_txt = f"{max(vram_used) / 1024:.1f}/{max(vram_tot) / 1024:.1f}G"
            elif vram_used:
                vr_txt = f"{max(vram_used) / 1024:.1f}G"
            else:
                vr_txt = "—"
            telemetry_summary = f"{sm_txt} {vr_txt}"
        else:
            telemetry_summary = "—"

        exp = exps_by_id.get(str(att.get("experiment_id") or ""), {})
        arm_name = str(att.get("arm_name") or exp.get("arm_name") or aid)
        prog = att.get("progress") if isinstance(att.get("progress"), Mapping) else {}
        att_m = att.get("metrics") if isinstance(att.get("metrics"), Mapping) else {}
        ep = (exp.get("eval_contract") or {}).get("endpoint") if isinstance(exp, Mapping) else None

        cur_stage_id = str(cur_stage.get("stage_id")) if cur_stage is not None else None
        prog_stage_id = str(prog.get("stage_id")) if prog.get("stage_id") is not None else None
        stale_fit_prog = (
            cur_stage is not None
            and prog_stage_id is not None
            and prog_stage_id != cur_stage_id
        )

        cur_elapsed_s: float | None = None
        if cur_stage is not None:
            started_dt = _parse_iso_utc(cur_stage.get("started_at_utc"))
            if started_dt is not None:
                cur_elapsed_s = round(max(0.0, (ref_now - started_dt).total_seconds()), 1)

        step_out: int | None = None
        total_steps_out: int | None = None
        loss_out: float | None = None
        sps_out: float | None = None
        eta_out: float | None = None
        log_age_out: float | None = None
        timeout_risk_out = False
        rec_timeout_out: int | None = None

        if cur_stage is not None:
            if not stale_fit_prog and _is_num(prog.get("step")) and _is_num(prog.get("total_steps")):
                step_out = int(prog["step"])
                total_steps_out = int(prog["total_steps"])
                p_parts = [f"{step_out}/{total_steps_out}"]
                if _is_num(prog.get("loss")):
                    loss_out = round(float(prog["loss"]), 4)
                    p_parts.append(f"loss={loss_out:.4f}")
                if _is_num(prog.get("sec_per_step")):
                    sps_out = round(float(prog["sec_per_step"]), 3)
                    p_parts.append(f"{sps_out:.2f}s/st")
                if _is_num(prog.get("eta_s")):
                    eta_out = round(float(prog["eta_s"]), 1)
                    p_parts.append(f"ETA={_fmt_duration(eta_out)}")
                if _is_num(prog.get("last_log_age_s")):
                    log_age_out = round(float(prog["last_log_age_s"]), 1)
                    p_parts.append(f"log={int(round(log_age_out))}s")
                if prog.get("timeout_risk") is True:
                    cur_spec = cur_stage.get("spec") if isinstance(cur_stage.get("spec"), Mapping) else {}
                    stg_t_lim = cur_spec.get("timeout_s")
                    still_at_risk = True
                    if _is_num(stg_t_lim) and float(stg_t_lim) > 0.0 and cur_elapsed_s is not None:
                        t_lim_f = float(stg_t_lim)
                        rem_t = max(0.0, t_lim_f - cur_elapsed_s)
                        in_warmup = (
                            t_lim_f >= 600.0
                            and cur_elapsed_s < 120.0
                            and total_steps_out is not None
                            and total_steps_out > 0
                            and step_out is not None
                            and step_out < 20
                            and step_out < 0.05 * total_steps_out
                        )
                        if in_warmup or (eta_out is not None and eta_out <= rem_t * 0.90):
                            still_at_risk = False
                    if still_at_risk:
                        timeout_risk_out = True
                        if _is_num(prog.get("recommended_timeout_s")):
                            rec_timeout_out = int(prog["recommended_timeout_s"])
                        over_s = prog.get("projected_overrun_s")
                        p_parts.append(
                            f"TIMEOUT_RISK(+{int(round(float(over_s)))}s)" if _is_num(over_s) else "TIMEOUT_RISK"
                        )
                progress_summary = " ".join(p_parts)
            else:
                if cur_elapsed_s is not None:
                    progress_summary = f"running {_fmt_compact_elapsed(cur_elapsed_s)}"
                else:
                    progress_summary = f"{cur_stage.get('state') or 'running'}".lower()
                if not stale_fit_prog and _is_num(prog.get("last_log_age_s")):
                    log_age_out = round(float(prog["last_log_age_s"]), 1)
                    progress_summary += f" (log={int(round(log_age_out))}s)"
        elif att_m:
            if ep and _is_num(att_m.get(ep)):
                progress_summary = _format_metric_kv(str(ep), att_m[ep])
            else:
                mk, mv = next(iter(sorted(att_m.items())))
                progress_summary = _format_metric_kv(str(mk), mv)
        elif _is_num(prog.get("step")) and _is_num(prog.get("total_steps")):
            step_out = int(prog["step"])
            total_steps_out = int(prog["total_steps"])
            progress_summary = f"{step_out}/{total_steps_out}"
            if _is_num(prog.get("loss")):
                loss_out = round(float(prog["loss"]), 4)
                progress_summary += f" loss={loss_out:.4f}"
        else:
            progress_summary = "—"

        err_text: str | None = None
        if fail_stage is not None:
            f_ext = (
                fail_stage.get("external_checkpoint")
                if isinstance(fail_stage.get("external_checkpoint"), Mapping)
                else {}
            )
            err_raw = f_ext.get("settlement_error") or f_ext.get("preparation_error")
            if err_raw:
                err_text = str(err_raw)
            elif f_ext.get("timed_out"):
                err_text = f"TIMED_OUT ({fail_stage.get('stage_id')})"
            elif fail_stage.get("exit_code") is not None:
                err_text = f"exit={fail_stage.get('exit_code')} ({fail_stage.get('stage_id')})"

        state_rank = {
            "RUNNING": 0, "STARTING": 1, "UNKNOWN": 2, "READY": 3, "QUEUED": 3, "PARKED": 4,
            "FAILED": 5, "CRASHED": 5, "TIMED_OUT": 5, "SUCCEEDED": 6, "REUSED": 6, "CANCELLED": 7,
        }.get(state, 8)
        row_entry: dict[str, Any] = {
            "study_id": sid,
            "attempt_id": aid,
            "arm_name": arm_name,
            "state": state,
            "dag_summary": dag_summary,
            "active_stage": cur_stage_id,
            "host_id": host_name if (accel_rids or cpu_rids) else None,
            "gpu_summary": gpu_summary,
            "telemetry_summary": telemetry_summary,
            "progress_summary": progress_summary,
            "step": step_out,
            "total_steps": total_steps_out,
            "loss": loss_out,
            "sec_per_step": sps_out,
            "eta_s": eta_out,
            "elapsed_s": cur_elapsed_s,
            "last_log_age_s": log_age_out,
            "timeout_risk": timeout_risk_out,
            "recommended_timeout_s": rec_timeout_out,
            "measurement_validity": str(att.get("measurement_validity") or "NOT_MEASURED"),
            "scientific_assessment": str(att.get("scientific_assessment") or "PENDING"),
            "error": err_text,
            "_sort": (state_rank, -int(att.get("attempt_no", 1) or 1), sid, arm_name),
        }
        if include_stages:
            stage_items: list[dict[str, Any]] = []
            for s_item in ordered_stages:
                s_spec = s_item.get("spec") if isinstance(s_item.get("spec"), Mapping) else {}
                s_ext = (
                    s_item.get("external_checkpoint")
                    if isinstance(s_item.get("external_checkpoint"), Mapping)
                    else {}
                )
                s_err = s_ext.get("settlement_error") or s_ext.get("preparation_error")
                if not s_err and s_ext.get("timed_out"):
                    s_err = "TIMED_OUT"
                s_start = _parse_iso_utc(s_item.get("started_at_utc"))
                s_fin = _parse_iso_utc(s_item.get("finished_at_utc"))
                s_dur: float | None = None
                if s_start is not None and s_fin is not None:
                    s_dur = round(max(0.0, (s_fin - s_start).total_seconds()), 2)
                elif s_start is not None and s_item.get("state") in {"RUNNING", "STARTING"}:
                    s_dur = round(max(0.0, (ref_now - s_start).total_seconds()), 2)
                s_rids = [str(r) for r in (s_item.get("reserved_resource_ids") or ())]
                s_host: str | None = None
                for sr in s_rids:
                    if ":cpu:" in sr:
                        s_host = sr.split(":cpu:", 1)[0]
                        break
                    if sr.count(":") >= 2 and not sr.startswith(("cpu:", "ram:")):
                        s_host = sr.split(":", 1)[0]
                        break
                    if sr.startswith(("cpu:", "nvidia:", "gpu:")):
                        s_host = "local"
                stage_items.append({
                    "stage_id": s_item.get("stage_id"),
                    "role": s_item.get("role"),
                    "state": s_item.get("state"),
                    "optional": bool(s_spec.get("optional", False)),
                    "host_id": s_host,
                    "elapsed_s": s_dur,
                    "exit_code": s_item.get("exit_code"),
                    "error": str(s_err) if s_err else None,
                })
            row_entry["stages"] = stage_items
        run_rows.append(row_entry)

    run_rows.sort(key=lambda r: r["_sort"])
    max_items = max(1, int(limit))
    selected = run_rows[:max_items]
    for r in selected:
        r.pop("_sort", None)
    precomputed_debt = wire.get("reporting_debt")
    if (
        isinstance(precomputed_debt, Mapping)
        and "open_obligations" in precomputed_debt
        and reporting_config is None
        and not external_publications
        and now_utc is None
    ):
        reporting_debt: dict[str, Any] = dict(precomputed_debt)
    else:
        reporting_debt = compute_reporting_debt(
            wire,
            reporting_config=reporting_config,
            study_id=study_id,
            now_utc=ref_now,
            external_publications=external_publications,
        )
    return {
        "schema": "looplab.runs/v1",
        "study_id": study_id,
        "count": len(selected),
        "total_matched": len(run_rows),
        "runs": selected,
        "reporting_debt": reporting_debt,
        "pending_report_obligations": list(reporting_debt.get("open_obligations") or ()),
        "report_stale": bool(reporting_debt.get("report_stale")),
    }


__all__ = [
    "build_runs_payload",
    "collect_service_gpu_devices",
]
