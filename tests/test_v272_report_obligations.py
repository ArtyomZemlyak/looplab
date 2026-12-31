"""LoopLab v2.7.2 Level-2 automatic report freshness & obligation tests (strictly CPU-only, python -O safe)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
from typing import Any

from fastapi.testclient import TestClient
import pytest
import yaml

from looplab import __version__
from looplab.adapters.compute.accelerators import SimulatedAcceleratorProvider
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.http_server import HeaderAuth
from looplab.clients.sdk import LoopLabClient
from looplab.clients.stdlib_mcp import MCPServer
from looplab.core.meter import METER_BYTE_LIMIT
from looplab.core.policy import REPORT_PUBLICATION_KIND
from looplab.protocol import dto as d
from looplab.runtime.multi_arm import RECIPE_SCHEMA_V23, submit_multi_arm
from looplab.runtime.project_config import compute_closure_digest


def _chk(cond: bool, msg: str = "") -> None:
    if not cond:
        raise AssertionError(msg or "v2.7.2 check failed")


def _run_cli(args: list[str], *, client: LoopLabClient | None = None) -> tuple[int, Any]:
    buf = io.StringIO()
    rc = cli.main(args, client=client, stdout=buf)
    raw = buf.getvalue().strip()
    if "--json" in args:
        return rc, json.loads(raw) if raw else {}
    return rc, raw


def _setup_workspace(
    ws: Path,
    *,
    reporting_doc: dict[str, Any] | None = None,
    reporting_filename: str = "reporting.yaml",
    eval_script_body: str | None = None,
) -> None:
    ws.mkdir(parents=True, exist_ok=True)
    cfg_dir = ws / ".looplab"
    cfg_dir.mkdir(parents=True, exist_ok=True)

    ev_script = ws / "eval_cpu.py"
    ev_script.write_text(
        eval_script_body
        or "import json, os\nopen(os.environ['LOOPLAB_METRICS_PATH'], 'w').write(json.dumps({'score': 0.91}))\n",
        encoding="utf-8",
    )
    argv = ("python3", "eval_cpu.py")
    sha = compute_closure_digest(ws, argv, ("eval_cpu.py",))
    (cfg_dir / "evaluators.yaml").write_text(
        yaml.safe_dump({
            "schema_version": "looplab.evaluators/v1",
            "evaluators": [{
                "eval_contract_id": "cpu_eval",
                "release_id": "rel-v1",
                "endpoint": "score",
                "direction": "max",
                "inferential_tier": "EXPLORATORY",
                "argv": list(argv),
                "closure_files": ["eval_cpu.py"],
                "closure_sha256": sha,
            }],
        }, sort_keys=False),
        encoding="utf-8",
    )
    if reporting_doc is not None:
        (cfg_dir / reporting_filename).write_text(
            yaml.safe_dump(reporting_doc, sort_keys=False),
            encoding="utf-8",
        )


def test_v272_trigger1_admit_dedupe_and_trigger2_settle_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trigger 1 creates/coalesces per study; Trigger 2 upgrades priority on SUCCEEDED/FAILED/CANCELLED."""
    _chk(__version__ in {"2.7.2", "2.7.3", "2.8.0"}, f"Expected version 2.7.2/2.7.3/2.8.0, got {__version__}")
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    _setup_workspace(ws, reporting_doc={
        "schema_version": "looplab.reporting/v1",
        "auto_obligations": True,
        "target_ref": "wiki:live-report",
        "max_silence_hours": 3.0,
        "validator_cmd": ["python3", "check_report.py", "--target", "{target_ref}"],
    })
    (ws / "fit_ok.py").write_text("print('fit ok')\n", encoding="utf-8")
    (ws / "fit_fail.py").write_text("import sys; sys.exit(2)\n", encoding="utf-8")

    sim_inv = SimulatedAcceleratorProvider("nvidia", count=2, cpu_cores=8, ram_mib=32000)
    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, inventory_provider=sim_inv,
    ) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        for sid in ("s-rep-1", "s-rep-2"):
            rc, _ = _run_cli(
                ["start", sid, "--preset", "classic-ml-fast", "--contract", "cpu_eval",
                 "--workspace", str(ws), "--json"],
                client=client,
            )
            _chk(rc == 0, f"start {sid} failed")

        # Admit 3 attempts in s-rep-1 (one ok+score, one failing, one parked for cancel) and 1 in s-rep-2
        rep1 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "s-rep-1",
            "eval_contract_id": "cpu_eval",
            "arms": [
                {
                    "arm_id": "arm-ok",
                    "stages": [
                        {"id": "fit", "role": "fit", "argv": ["python3", "fit_ok.py"], "resources": {"cpu_cores": 1}},
                        {"id": "score", "role": "score", "needs": ["fit"], "evaluator_ref": "contract:cpu_eval"},
                    ],
                },
                {
                    "arm_id": "arm-fail",
                    "stages": [
                        {"id": "fit", "role": "fit", "argv": ["python3", "fit_fail.py"], "resources": {"cpu_cores": 1}},
                    ],
                },
                {
                    "arm_id": "arm-cancel",
                    "start_parked": True,
                    "stages": [
                        {"id": "fit", "role": "fit", "argv": ["python3", "fit_ok.py"], "resources": {"cpu_cores": 1}},
                    ],
                },
            ],
        }, workspace=ws)
        aid_ok = rep1["arm-ok"].body["response"]["attempt"]["attempt_id"]
        aid_fail = rep1["arm-fail"].body["response"]["attempt"]["attempt_id"]
        aid_cancel = rep1["arm-cancel"].body["response"]["attempt"]["attempt_id"]

        rep2 = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "s-rep-2",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "arm-other",
                "stages": [
                    {"id": "fit", "role": "fit", "argv": ["python3", "fit_ok.py"], "resources": {"cpu_cores": 1}},
                ],
            }],
        }, workspace=ws)
        aid_other = rep2["arm-other"].body["response"]["attempt"]["attempt_id"]

        # Trigger 1 + Deduplication check: s-rep-1 has EXACTLY 1 open report_publication obligation!
        snap1 = client.status(study_id="s-rep-1", detail="full")
        obs1 = [o for o in snap1["obligations"] if o["kind"] == REPORT_PUBLICATION_KIND]
        _chk(len(obs1) == 1, f"Expected 1 coalesced obligation for s-rep-1, got {len(obs1)}")
        ob1 = obs1[0]
        _chk(ob1["state"] == "PENDING", f"Unexpected state: {ob1['state']}")
        _chk(ob1["priority_class"] == "should", f"Expected priority=should on admit, got {ob1['priority_class']}")
        _chk(ob1.get("blocks_transition") is None, f"report_publication must not block GPU release: {ob1}")
        _chk(
            ob1["coalesce_key"] in {
                f"{REPORT_PUBLICATION_KIND}:s-rep-1",
                f"{REPORT_PUBLICATION_KIND}:s-rep-1:wiki:live-report",
            },
            f"Unexpected coalesce_key: {ob1['coalesce_key']}",
        )
        ctx1 = ob1["envelope"]["context"]
        _chk(ctx1["reason"] == "attempt_admitted", f"Expected attempt_admitted, got {ctx1['reason']}")
        _chk(ctx1["target_ref"] == "wiki:live-report", f"Unexpected target_ref: {ctx1['target_ref']}")
        _chk(
            ctx1["validator_cmd"] == ["python3", "check_report.py", "--target", "{target_ref}"],
            f"Unexpected validator_cmd: {ctx1['validator_cmd']}",
        )
        _chk(
            set(ctx1["pending_attempt_ids"]) == {aid_ok, aid_fail, aid_cancel},
            f"Expected all 3 admitted attempts accumulated, got {ctx1['pending_attempt_ids']}",
        )
        _chk(
            set(ctx1["admitted_attempt_ids"]) == {aid_ok, aid_fail, aid_cancel},
            f"Expected all 3 in admitted_attempt_ids, got {ctx1['admitted_attempt_ids']}",
        )
        _chk(
            ctx1["settled_attempt_ids"] == [],
            f"Expected empty settled_attempt_ids, got {ctx1['settled_attempt_ids']}",
        )

        # s-rep-2 has its own separate obligation (no cross-study pollution)
        snap2 = client.status(study_id="s-rep-2", detail="full")
        obs2 = [o for o in snap2["obligations"] if o["kind"] == REPORT_PUBLICATION_KIND]
        _chk(len(obs2) == 1, f"Expected 1 obligation for s-rep-2, got {len(obs2)}")
        _chk(obs2[0]["envelope"]["context"]["pending_attempt_ids"] == [aid_other], "Cross-study attempt leak")

        # Verify obligation_kinds table automatically registered report_publication
        with sqlite3.connect(state_dir / "authority.sqlite") as conn:
            kinds = {row[0] for row in conn.execute("SELECT kind_id FROM obligation_kinds")}
        _chk(REPORT_PUBLICATION_KIND in kinds, f"report_publication missing from obligation_kinds: {kinds}")

        # Run supervisor to settle arm-ok (SUCCEEDED + VALID_OBSERVED) and arm-fail (FAILED)
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        try:
            client.wait(targets=[aid_ok, aid_fail], timeout_s=20.0)
        finally:
            _chk(runtime.supervisor.stop(timeout_s=5.0), "supervisor failed to stop")
        # Ensure stage release_pending flags are flushed deterministically before finish()
        for _ in range(5):
            runtime.supervisor.tick()
            st_check = client.status(study_id="s-rep-1", detail="full")
            if all(not st.get("release_pending") for st in st_check.get("stages", ())):
                break

        # Cancel arm-cancel directly (CANCELLED via queue revision)
        client.cancel("s-rep-1", aid_cancel, reason="Cancelled in test")

        # Trigger 2 check: STILL 1 coalesced obligation, upgraded to priority=must, reason=attempt_settled!
        snap_after = client.status(study_id="s-rep-1", detail="full")
        obs_after = [o for o in snap_after["obligations"] if o["kind"] == REPORT_PUBLICATION_KIND]
        _chk(len(obs_after) == 1, f"Expected 1 coalesced obligation after settlements, got {len(obs_after)}")
        ob_up = obs_after[0]
        _chk(ob_up["obligation_id"] == ob1["obligation_id"], "Expected in-place update of same obligation_id")
        _chk(ob_up["priority_class"] == "must", f"Expected priority upgraded to must, got {ob_up['priority_class']}")
        ctx_up = ob_up["envelope"]["context"]
        _chk(ctx_up["reason"] == "attempt_settled", f"Expected reason=attempt_settled, got {ctx_up['reason']}")
        _chk(
            set(ctx_up["settled_attempt_ids"]) == {aid_ok, aid_fail, aid_cancel},
            f"Expected all 3 settled (SUCCEEDED/FAILED/CANCELLED), got {ctx_up['settled_attempt_ids']}",
        )
        att_ok = next(a for a in snap_after["attempts"] if a["attempt_id"] == aid_ok)
        att_fail = next(a for a in snap_after["attempts"] if a["attempt_id"] == aid_fail)
        att_cancel = next(a for a in snap_after["attempts"] if a["attempt_id"] == aid_cancel)
        _chk(att_ok["state"] == "SUCCEEDED" and att_ok["measurement_validity"] == "VALID_OBSERVED", "arm-ok invalid")
        _chk(att_fail["state"] == "FAILED", "arm-fail not FAILED")
        _chk(att_cancel["state"] == "CANCELLED", "arm-cancel not CANCELLED")

        # Finish study while MUST report_publication is open -> enters DRAINING blocked ONLY by obligation!
        fin_rep = client.call("finish", study_id="s-rep-1", intent="complete", summary="Done")["response"]
        _chk(fin_rep["study"]["state"] == "DRAINING", f"Expected DRAINING, got {fin_rep['study']['state']}")
        _chk(fin_rep["blockers"] == [ob_up["obligation_id"]], f"Expected only report ob in blockers: {fin_rep}")

        # Close via `ll report record` -> obligation SATISFIED and DRAINING study auto-completes!
        rc_rec, rec_body = _run_cli(
            ["report", "record", "--study", "s-rep-1", "--version", "12", "--validation-passed", "--json"],
            client=client,
        )
        _chk(rc_rec == 0 and rec_body.get("accepted") is True, f"report record failed: {rec_body}")
        _chk(ob_up["obligation_id"] in rec_body.get("closed_obligations", ()), "obligation not closed")

        snap_done = client.status(study_id="s-rep-1", detail="full")
        _chk(snap_done["studies"][0]["state"] == "COMPLETED", "DRAINING study should auto-complete after report ack")
        _chk(snap_done["reporting_debt"]["has_debt"] is False, "reporting_debt should be cleared")


def test_v272_fail_closed_validation_and_honest_closing_cycle2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail-closed on validator_passed=False / failing report / failing subprocess; honest closing + Cycle 2."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    marker = ws / "val_mode.txt"
    val_script = ws / "validate_live.py"
    _setup_workspace(ws, reporting_doc={
        "schema_version": "looplab.reporting/v1",
        "auto_obligations": True,
        "target_ref": "confluence:999001",
        "max_silence_hours": 3.0,
        "validator_cmd": ["python3", "validate_live.py", "{target_ref}", "{version}", "{output_json}"],
    })
    val_script.write_text(
        "import json, pathlib, sys\n"
        "target, ver, out_p = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "mode = pathlib.Path('val_mode.txt').read_text(encoding='utf-8').strip()\n"
        "if mode == 'fail':\n"
        "    doc = {'errors': 2, 'overall_ok': False, 'reason': 'Broken chart'}\n"
        "    pathlib.Path(out_p).write_text(json.dumps(doc), encoding='utf-8')\n"
        "    sys.exit(1)\n"
        "doc = {'errors': 0, 'overall_ok': True, 'target': target, 'version': ver}\n"
        "pathlib.Path(out_p).write_text(json.dumps(doc), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (ws / "noop.py").write_text("print('ok')\n", encoding="utf-8")

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(
            ["start", "s-fc", "--preset", "classic-ml-fast", "--contract", "cpu_eval",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc == 0, "start s-fc failed")

        rep_a = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "s-fc",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "arm-a",
                "stages": [{"id": "score", "role": "score", "evaluator_ref": "contract:cpu_eval"}],
            }],
        }, workspace=ws)
        aid_a = rep_a["arm-a"].body["response"]["attempt"]["attempt_id"]
        runtime.supervisor._interval = 0.05
        runtime.supervisor.start()
        try:
            client.wait(targets=[aid_a], timeout_s=15.0)
        finally:
            _chk(runtime.supervisor.stop(timeout_s=5.0), "stop failed")

        snap0 = client.status(study_id="s-fc", detail="full")
        ob1_id = next(o["obligation_id"] for o in snap0["obligations"] if o["kind"] == REPORT_PUBLICATION_KIND)

        # (A) Explicit --no-validation-passed -> FAIL-CLOSED (HTTP 422, stays RETRY_WAIT, 0 publications)
        rc_a, body_a = _run_cli(
            ["report", "record", "--study", "s-fc", "--version", "10", "--no-validation-passed", "--json"],
            client=client,
        )
        _chk(rc_a == 1 and body_a.get("accepted") is False, f"Expected failure on --no-validation-passed: {body_a}")
        _chk(body_a.get("closed_obligations") == [], "Must not close obligation on fail")
        _chk(runtime.publications.jobs(runtime.namespace_id) == (), "Must not write to publications.sqlite on fail")
        ob_after_a = next(
            o for o in client.status(study_id="s-fc", detail="full")["obligations"]
            if o["obligation_id"] == ob1_id
        )
        _chk(ob_after_a["state"] == "RETRY_WAIT", f"Expected RETRY_WAIT (still open!), got {ob_after_a['state']}")

        # (B) Failing --validation-report JSON even with --validation-passed -> FAIL-CLOSED!
        bad_report = tmp_path / "bad_val.json"
        bad_report.write_text(
            json.dumps({"errors": 3, "overall_ok": False, "reason": "Missing section"}),
            encoding="utf-8",
        )
        rc_b, body_b = _run_cli(
            ["report", "record", "--study", "s-fc", "--version", "10",
             "--validation-report", str(bad_report), "--validation-passed", "--json"],
            client=client,
        )
        _chk(
            rc_b == 1 and body_b.get("accepted") is False,
            f"Failing report must override --validation-passed: {body_b}",
        )
        _chk(runtime.publications.jobs(runtime.namespace_id) == (), "Must not write publication on bad report")

        # (C) Auto subprocess --run-validator when validator script fails -> FAIL-CLOSED!
        marker.write_text("fail\n", encoding="utf-8")
        rc_c, body_c = _run_cli(
            ["report", "publish", "--study", "s-fc", "--version", "10",
             "--run-validator", "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc_c == 1 and body_c.get("accepted") is False, f"Failing validator_cmd must fail-closed: {body_c}")
        _chk("Broken chart" in str(body_c.get("reason") or ""), f"Expected validator error reason: {body_c}")
        _chk(
            runtime.publications.jobs(runtime.namespace_id) == (),
            "Must not write publication on failing validator_cmd",
        )

        # (D) Raw `ll ack` with validator_passed=False -> FAIL-CLOSED!
        claimed = client.call(
            "next", study_id="s-fc", kinds=[REPORT_PUBLICATION_KIND], claim=True, target_obligation_id=ob1_id,
        )["response"]["obligation"]
        ack_bad = client.call(
            "ack",
            obligation_id=ob1_id,
            claim_rev=claimed["claim"]["claim_rev"],
            status="ok",
            envelope=claimed["envelope"],
            payload={"target_ref": "confluence:999001", "version": "10", "validator_passed": False},
        )["response"]["obligation"]
        _chk(ack_bad["state"] == "RETRY_WAIT", f"Raw ack fail-closed must stay RETRY_WAIT, got {ack_bad['state']}")
        _chk(ack_bad["receipt"]["accepted"] is False, "Expected accepted=False")
        _chk(runtime.publications.jobs(runtime.namespace_id) == (), "Raw ack fail-closed wrote publication!")

        # (E) Honest closing via `--run-validator` when validator passes (using `ll report publish` alias)!
        marker.write_text("pass\n", encoding="utf-8")
        rc_ok, body_ok = _run_cli(
            ["report", "publish", "--study", "s-fc", "--version", "11", "--run-validator",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc_ok == 0 and body_ok.get("accepted") is True, f"Expected passing publish: {body_ok}")
        _chk(body_ok.get("validator_passed") is True, "Expected validator_passed=True")
        _chk(body_ok.get("closed_obligations") == [ob1_id], f"Expected ob1 closed: {body_ok}")
        _chk(body_ok.get("covered_attempt_ids") == [aid_a], f"Unexpected covered attempts: {body_ok}")
        _chk(bool(body_ok.get("published_at_utc")), "Missing published_at_utc")
        _chk(bool(body_ok.get("evidence_ref")), "Missing evidence_ref")

        # Verify durable publication record in publications.sqlite!
        pub_jobs = runtime.publications.jobs(runtime.namespace_id)
        _chk(len(pub_jobs) == 1, f"Expected 1 PUBLISHED job in publications.sqlite, got {len(pub_jobs)}")
        _chk(pub_jobs[0].status.value == "PUBLISHED", f"Unexpected pub status: {pub_jobs[0].status}")
        _chk(pub_jobs[0].receipt is not None and pub_jobs[0].receipt.version == "11", "Wrong receipt version")
        pub_recs = runtime.publications.external_publication_records(runtime.namespace_id, study_id="s-fc")
        _chk(len(pub_recs) == 1 and pub_recs[0]["validator_passed"] is True, f"Bad external pub recs: {pub_recs}")
        _chk(pub_recs[0]["target_ref"] == "confluence:999001", f"Bad target_ref: {pub_recs}")
        _chk(pub_recs[0]["covered_attempt_ids"] == [aid_a], f"Bad covered_attempt_ids: {pub_recs}")

        # Verify journal_events recorded report.published
        events = runtime.authority.events(d.Cursor(0), 200, runtime.owner).items
        _chk(any(e.event_type == "report.published" for e in events), "Missing report.published journal event")

        # Cycle 2: admitting & settling arm-b creates a fresh Cycle-2 obligation (new obligation_id!)
        rep_b = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "s-fc",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "arm-b",
                "stages": [{"id": "score", "role": "score", "evaluator_ref": "contract:cpu_eval"}],
            }],
        }, workspace=ws)
        aid_b = rep_b["arm-b"].body["response"]["attempt"]["attempt_id"]
        snap_c2 = client.status(study_id="s-fc", detail="full")
        open_c2 = [
            o for o in snap_c2["obligations"]
            if o["kind"] == REPORT_PUBLICATION_KIND and o["state"] == "PENDING"
        ]
        _chk(len(open_c2) == 1 and open_c2[0]["obligation_id"] != ob1_id, f"Expected fresh Cycle 2 ob: {open_c2}")
        _chk(open_c2[0]["envelope"]["context"]["cycle"] == 2, f"Expected cycle=2: {open_c2[0]}")
        _chk(open_c2[0]["envelope"]["context"]["pending_attempt_ids"] == [aid_b], "Wrong Cycle 2 attempts")

        # Close Cycle 2 via passing --validation-report JSON (multi-page new_version auto-detection!)
        good_report = tmp_path / "good_val.json"
        good_report.write_text(
            json.dumps({"errors_count": 0, "overall_ok": True, "pages": [{"new_version": "12"}]}),
            encoding="utf-8",
        )
        rc_c2, body_c2 = _run_cli(
            ["report", "record", "--study", "s-fc", "--validation-report", str(good_report),
             "--state-dir", str(state_dir), "--json"],
            client=client,
        )
        _chk(rc_c2 == 0 and body_c2.get("version") == "12", f"Cycle 2 closing failed: {body_c2}")
        _chk(bool(body_c2.get("validation_report_ref")), "Expected CAS validation_report_ref")

        # Proactive publication when 0 open obligations exist -> succeeds and records v13!
        rc_pro, body_pro = _run_cli(
            ["report", "record", "--study", "s-fc", "--version", "13", "--validation-passed", "--json"],
            client=client,
        )
        _chk(
            rc_pro == 0 and body_pro.get("accepted") is True and body_pro.get("version") == "13",
            f"Proactive record failed: {body_pro}",
        )
        _chk(len(runtime.publications.jobs(runtime.namespace_id)) == 3, "Expected 3 total publications recorded")


def test_v272_trigger3_max_silence_hours_and_cross_cutting_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trigger 3 REPORT_STALE across ll status (meter/full/table), ll doctor, GET /api/runs, ll ps, and MCP."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    _setup_workspace(ws, reporting_doc={
        "schema_version": "looplab.reporting/v1",
        "auto_obligations": True,
        "target_ref": "wiki:telemetry-report",
        "max_silence_hours": 3.0,
    })
    (ws / "train.py").write_text("print('train')\n", encoding="utf-8")

    current_time = [datetime(2026, 12, 30, 8, 0, 0, tzinfo=timezone.utc)]
    sim_inv = SimulatedAcceleratorProvider("nvidia", count=2, cpu_cores=8, ram_mib=32000)

    with build_local_runtime(
        state_dir,
        volatile_demo=True,
        workspace=ws,
        inventory_provider=sim_inv,
        clock=lambda: current_time[0],
    ) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(
            ["start", "s-stale", "--preset", "classic-ml-fast", "--contract", "cpu_eval",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc == 0, "start s-stale failed")

        # Admit an attempt and place its stage into RUNNING state at T0 = 08:00 UTC
        rep = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "s-stale",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "long-train",
                "stages": [
                    {"id": "fit", "role": "fit", "argv": ["python3", "train.py"], "resources": {"cpu_cores": 1}},
                ],
            }],
        }, workspace=ws)
        aid = rep["long-train"].body["response"]["attempt"]["attempt_id"]
        st_inv = rep["long-train"].body["response"]["stages"][0]["invocation_key"]

        # Place & observe stage as RUNNING at T0 without launching a real long subprocess
        snap_init = runtime.authority.snapshot(d.AuthorityQuery(runtime.namespace_id, "s-stale"), runtime.owner)
        st_run = next(s for s in snap_init.stages if s.invocation_key == st_inv)
        pool = d.PoolRef("local")
        alloc_plan = runtime.allocator.plan(st_run.spec.resources, runtime.allocator.inventory(pool))
        _chk(isinstance(alloc_plan, d.AllocationPlan), f"Expected AllocationPlan, got {alloc_plan}")
        res_rcpt = runtime.allocator.reserve(alloc_plan, d.ActionKey(d.content_digest(("place", st_inv))))
        fence0 = d.ExecutionFence(snap_init.store_incarnation_id, 1)
        b_rcpt = runtime.isolation.prepare(
            d.BoundaryPlan(
                d.IsolationRequest(d.IsolationContour.L0, (), st_run.spec.resources),
                st_inv,
                fence0,
            ),
            d.ActionKey(d.content_digest(("boundary", st_inv))),
        )
        attest = runtime.isolation.attest(b_rcpt.ref, b_rcpt.nonce)
        grant_rcpt = runtime.service.grant_stage(
            d.StagePlacement(
                st_inv, res_rcpt, b_rcpt, attest,
                snap_init.store_incarnation_id, "grant-stale-1",
            ),
            runtime.owner,
        )
        _chk(grant_rcpt.error is None, f"grant_stage failed: {grant_rcpt.error}")
        fence = grant_rcpt.response["grant"].fence
        obs_start = runtime.service.observe_stage(
            d.StageUpdate(
                d.ExecutionObservation(
                    st_inv, fence, d.StageState.STARTING,
                    ref=d.ExecutionRef(st_inv, "pid:4242", "boot-1"),
                ),
                idempotency_key="obs-starting-1",
            ),
            runtime.owner,
        )
        _chk(obs_start.error is None, f"observe_stage STARTING failed: {obs_start.error}")
        obs_rcpt = runtime.service.observe_stage(
            d.StageUpdate(
                d.ExecutionObservation(
                    st_inv, fence, d.StageState.RUNNING,
                    ref=d.ExecutionRef(st_inv, "pid:4242", "boot-1"),
                    progress={"stage_id": "fit", "step": 100, "total_steps": 1000, "loss": 1.23},
                ),
                idempotency_key="obs-running-1",
            ),
            runtime.owner,
        )
        _chk(obs_rcpt.error is None, f"observe_stage failed: {obs_rcpt.error}")

        # Even if NEVER published yet, running > max_silence_hours triggers REPORT_STALE!
        current_time[0] += timedelta(hours=3, minutes=15)
        never_pub = client.status(study_id="s-stale", detail="full")
        _chk(
            never_pub["reporting_debt"]["report_stale"] is True,
            f"Never-published running >3h must be stale: {never_pub}",
        )
        _chk(never_pub["reporting_debt"]["last_published_at_utc"] is None, "Expected last_published_at_utc=None")
        _chk(never_pub["reporting_debt"]["report_age_hours"] == pytest.approx(3.25), "Wrong never-published age")

        # Record a confirmed publication v1 -> resets debt & silence clock!
        rc_p1, _ = _run_cli(
            ["report", "record", "--study", "s-stale", "--version", "1", "--validation-passed", "--json"],
            client=client,
        )
        _chk(rc_p1 == 0, "initial publication failed")

        # At pub_v1 + 2.0h (age = 2.0h < 3.0h): FRESH, NOT REPORT_STALE
        current_time[0] += timedelta(hours=2)
        meter_ok = client.status(study_id="s-stale", detail="meter")
        _chk(len(d.canonical_json(meter_ok)) <= METER_BYTE_LIMIT, "compact meter > 2048 B")
        _chk(meter_ok["reporting_debt"]["report_stale"] is False, f"Should not be stale at 2.0h: {meter_ok}")
        _chk(meter_ok["reporting_debt"]["age_h"] == pytest.approx(2.0), f"Unexpected age_h: {meter_ok}")

        # At pub_v1 + 3.5h (age = 3.5h >= 3.0h): REPORT_STALE triggers everywhere!
        current_time[0] += timedelta(hours=1, minutes=30)

        # 1. `ll status` compact meter + full + --table + `ll report status --table`
        meter_stale = client.status(study_id="s-stale", detail="meter")
        _chk(len(d.canonical_json(meter_stale)) <= METER_BYTE_LIMIT, "stale compact meter > 2048 B")
        _chk(meter_stale["reporting_debt"]["report_stale"] is True, f"Meter missing REPORT_STALE: {meter_stale}")
        _chk(meter_stale["reporting_debt"]["status"] == "REPORT_STALE", f"Meter status wrong: {meter_stale}")
        _chk(meter_stale["reporting_debt"]["age_h"] == pytest.approx(3.5), f"Wrong stale age_h: {meter_stale}")
        _chk(
            "REPORT_STALE" in str(meter_stale.get("next_hint") or ""),
            f"Missing REPORT_STALE next_hint: {meter_stale}",
        )

        full_stale = client.status(study_id="s-stale", detail="full")
        _chk(full_stale["reporting_debt"]["report_stale"] is True, "Full status missing report_stale")
        _chk(full_stale["reporting_debt"]["report_age_hours"] == pytest.approx(3.5), "Wrong full report_age_hours")

        rc_tbl, tbl_out = _run_cli(["status", "--study-id", "s-stale", "--table"], client=client)
        _chk(rc_tbl == 0 and "REPORTING DEBT" in tbl_out and "REPORT_STALE" in tbl_out, f"Bad status table:\n{tbl_out}")
        rc_rs_tbl, rs_tbl = _run_cli(["report", "status", "--study", "s-stale", "--table"], client=client)
        _chk(
            rc_rs_tbl == 0 and "REPORTING DEBT" in rs_tbl and "REPORT_STALE" in rs_tbl,
            f"Bad report status:\n{rs_tbl}",
        )

        # 2. `ll doctor` reporting_freshness check
        doc_reply = cli.run_doctor(state_dir=state_dir, workspace=ws, client=client)
        fresh_chk = next((c for c in doc_reply.body["checks"] if c["check"] == "reporting_freshness"), None)
        _chk(fresh_chk is not None, f"Missing reporting_freshness check: {doc_reply.body['checks']}")
        _chk(fresh_chk["ok"] is False and fresh_chk["report_stale"] is True, f"Bad doctor check: {fresh_chk}")
        _chk(fresh_chk["report_age_hours"] == pytest.approx(3.5), f"Wrong doctor age: {fresh_chk}")
        _chk(any("REPORT_STALE" in w and "ll report record" in w for w in doc_reply.body["warnings"]),
             f"Missing REPORT_STALE doctor warning: {doc_reply.body['warnings']}")

        # 3. `GET /api/runs` & `ll ps` (JSON + ASCII table)
        auth = HeaderAuth(owners={"tok-owner": runtime.owner})
        app = runtime.create_http_app(auth=auth)
        with TestClient(app) as http_client:
            r_runs = http_client.get("/api/runs?study_id=s-stale", headers={"X-LoopLab-Owner": "tok-owner"})
            _chk(r_runs.status_code == 200, f"/api/runs failed: {r_runs.text}")
            runs_json = r_runs.json()
            _chk(runs_json["report_stale"] is True, f"/api/runs missing report_stale: {runs_json}")
            _chk(runs_json["reporting_debt"]["report_age_hours"] == pytest.approx(3.5), "/api/runs wrong age")

        rc_ps, ps_tbl = _run_cli(["ps", "s-stale"], client=client)
        _chk(rc_ps == 0 and "REPORT_STALE" in ps_tbl and "3.50h" in ps_tbl, f"Bad ll ps output:\n{ps_tbl}")

        # 4. Trigger 3 auto-obligation creation (idempotent!)
        opened = runtime.service.ensure_stale_report_obligations(runtime.owner)
        _chk(len(opened) == 1, f"Expected 1 stale obligation opened, got {len(opened)}")
        _chk(opened[0].priority_class == d.PriorityClass.MUST, "Stale obligation must be MUST priority")
        _chk(opened[0].envelope.context["report_stale"] is True, "Missing report_stale=True in context")
        _chk(opened[0].envelope.context["report_age_hours"] == pytest.approx(3.5), "Missing report_age_hours")
        opened_again = runtime.service.ensure_stale_report_obligations(runtime.owner)
        _chk(opened_again == (), f"Expected idempotent 0 writes on second stale check, got {opened_again}")

        # 5. MCP visibility (`status`, `looplab_status`, `looplab_runs`, `looplab_report_record`)
        mcp_canon = MCPServer(client, include_helpers=False)
        canon_tools = mcp_canon.handle({"jsonrpc": "2.0", "id": 0, "method": "tools/list", "params": {}})
        _chk(len(canon_tools["result"]["tools"]) == 6, f"Expected 6 canonical MCP tools, got {canon_tools}")
        mcp = MCPServer(client, include_helpers=True)
        tools_res = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in tools_res["result"]["tools"]}
        expected_mcp = {"status", "looplab_status", "looplab_runs", "looplab_report_record"}
        _chk(expected_mcp <= tool_names, f"Missing MCP tools: {tool_names}")

        mcp_st = mcp.handle({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "looplab_status", "arguments": {"study_id": "s-stale"}},
        })
        _chk(not mcp_st["result"]["isError"], f"MCP looplab_status error: {mcp_st}")
        _chk(mcp_st["result"]["structuredContent"]["report_stale"] is True, "MCP looplab_status missing report_stale")
        _chk(len(mcp_st["result"]["structuredContent"]["pending_report_obligations"]) == 1, "MCP missing pending ob")

        mcp_runs = mcp.handle({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "looplab_runs", "arguments": {"study_id": "s-stale"}},
        })
        _chk(mcp_runs["result"]["structuredContent"]["report_stale"] is True, "MCP looplab_runs missing report_stale")

        # Close via MCP `looplab_report_record` -> clears REPORT_STALE immediately!
        mcp_rec = mcp.handle({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {
                "name": "looplab_report_record",
                "arguments": {
                    "study_id": "s-stale",
                    "version": "2",
                    "validation_passed": True,
                    "attempt_ids": [aid],
                },
            },
        })
        _chk(not mcp_rec["result"]["isError"], f"MCP looplab_report_record failed: {mcp_rec}")
        _chk(mcp_rec["result"]["structuredContent"]["accepted"] is True, "MCP record not accepted")

        # Verify FRESH immediately after confirmed publication!
        full_fresh = client.status(study_id="s-stale", detail="full")
        _chk(full_fresh["reporting_debt"]["report_stale"] is False, "Still stale after publication!")
        _chk(full_fresh["reporting_debt"]["has_debt"] is False, "Still has_debt after publication!")
        _chk(full_fresh["reporting_debt"]["report_age_hours"] == pytest.approx(0.0), "Age did not reset to 0.0")
        doc_fresh = cli.run_doctor(state_dir=state_dir, workspace=ws, client=client)
        fresh_chk2 = next(c for c in doc_fresh.body["checks"] if c["check"] == "reporting_freshness")
        _chk(fresh_chk2["ok"] is True and fresh_chk2["report_stale"] is False, f"Doctor not fresh: {fresh_chk2}")


def test_v272_publisher_yaml_strategy_policy_and_legacy_db_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify .looplab/publisher.yaml, study strategy reporting_policy, and 100% pre-v2.7.2 SQLite compatibility."""
    # (1) .looplab/publisher.yaml discovery with stale_report_hours alias
    ws_pub = tmp_path / "ws_pub"
    state_pub = tmp_path / "state_pub"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_pub))
    _setup_workspace(ws_pub, reporting_filename="publisher.yaml", reporting_doc={
        "schema_version": "looplab.publisher/v1",
        "auto_obligations": True,
        "target_ref": "markdown:reports/campaign.md",
        "stale_report_hours": 2.5,
    })
    with build_local_runtime(state_pub, volatile_demo=True, workspace=ws_pub) as rt_pub:
        c_pub = LoopLabClient(rt_pub.service, rt_pub.owner)
        rc, _ = _run_cli(
            ["start", "s-pub", "--preset", "classic-ml-fast", "--contract", "cpu_eval",
             "--workspace", str(ws_pub), "--json"],
            client=c_pub,
        )
        _chk(rc == 0, "start s-pub failed")
        submit_multi_arm(c_pub, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "s-pub",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "a1",
                "stages": [{"id": "score", "role": "score", "evaluator_ref": "contract:cpu_eval"}],
            }],
        }, workspace=ws_pub)
        snap_pub = c_pub.status(study_id="s-pub", detail="full")
        obs_pub = [o for o in snap_pub["obligations"] if o["kind"] == REPORT_PUBLICATION_KIND]
        _chk(len(obs_pub) == 1, "publisher.yaml failed to create report_publication obligation")
        _chk(obs_pub[0]["envelope"]["context"]["target_ref"] == "markdown:reports/campaign.md", "Wrong target_ref")
        _chk(obs_pub[0]["envelope"]["context"]["max_silence_hours"] == pytest.approx(2.5), "Wrong stale_report_hours")

    # (2) Study experiment_strategy.reporting_policy without any .looplab/reporting.yaml
    ws_strat = tmp_path / "ws_strat"
    state_strat = tmp_path / "state_strat"
    _setup_workspace(ws_strat, reporting_doc=None)
    with build_local_runtime(state_strat, volatile_demo=True, workspace=ws_strat) as rt_strat:
        c_strat = LoopLabClient(rt_strat.service, rt_strat.owner)
        rc, _ = _run_cli(
            ["start", "s-strat", "--preset", "classic-ml-fast", "--contract", "cpu_eval",
             "--workspace", str(ws_strat), "--json"],
            client=c_strat,
        )
        _chk(rc == 0, "start s-strat failed")
        c_strat.call("submit", kind="amend", study_id="s-strat", protocol_rev=1, driver_term=1, payload={
            "reason": "Enable per-study reporting policy",
            "plan": {
                "strategy": {
                    "mode": "freehand",
                    "reporting_policy": {
                        "auto_obligations": True,
                        "target_ref": "external:study-doc",
                        "max_silence_hours": 4.0,
                    },
                },
            },
        })
        submit_multi_arm(c_strat, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "s-strat",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "a1",
                "stages": [{"id": "score", "role": "score", "evaluator_ref": "contract:cpu_eval"}],
            }],
        }, workspace=ws_strat)
        snap_st = c_strat.status(study_id="s-strat", detail="full")
        obs_st = [o for o in snap_st["obligations"] if o["kind"] == REPORT_PUBLICATION_KIND]
        _chk(len(obs_st) == 1, "study reporting_policy failed to create obligation")
        _chk(obs_st[0]["envelope"]["context"]["target_ref"] == "external:study-doc", "Wrong strategy target_ref")

    # (3) 100% Backward compatibility with pre-v2.7.2 authority.sqlite (schema_version=3, no report_publication kind)
    ws_leg = tmp_path / "ws_legacy"
    state_leg = tmp_path / "state_legacy"
    _setup_workspace(ws_leg, reporting_doc=None)

    # Create a legacy DB state (simulating v2.7.1 with auto_obligations off & an existing study + attempt)
    with build_local_runtime(state_leg, volatile_demo=True, workspace=ws_leg) as rt_v271:
        c_old = LoopLabClient(rt_v271.service, rt_v271.owner)
        rc, _ = _run_cli(
            ["start", "legacy-study", "--preset", "classic-ml-fast", "--contract", "cpu_eval",
             "--workspace", str(ws_leg), "--json"],
            client=c_old,
        )
        _chk(rc == 0, "legacy study start failed")
        submit_multi_arm(c_old, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "legacy-study",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "old-arm",
                "stages": [{"id": "score", "role": "score", "evaluator_ref": "contract:cpu_eval"}],
            }],
        }, workspace=ws_leg)
        with sqlite3.connect(state_leg / "authority.sqlite") as conn:
            ver_before = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
            kinds_before = {r[0] for r in conn.execute("SELECT kind_id FROM obligation_kinds")}
        _chk(ver_before == "3", f"Expected schema_version=3, got {ver_before}")
        _chk(REPORT_PUBLICATION_KIND not in kinds_before, "Legacy DB should not yet have report_publication kind")

    # Re-open the EXACT same legacy DB with v2.7.2 flags enabled (zero migrations, zero data loss!)
    with build_local_runtime(
        state_leg,
        volatile_demo=True,
        workspace=ws_leg,
        auto_report_obligations=True,
        report_max_silence_hours=3.0,
        report_target_ref="wiki:migrated-live",
    ) as rt_v272:
        c_new = LoopLabClient(rt_v272.service, rt_v272.owner)
        with sqlite3.connect(state_leg / "authority.sqlite") as conn:
            ver_after = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
        _chk(ver_after == "3", f"Schema version must remain 3 (zero breaking migrations), got {ver_after}")

        snap_before_new = c_new.status(study_id="legacy-study", detail="full")
        _chk(len(snap_before_new["attempts"]) == 1, "Legacy attempt lost on reopen!")
        _chk(snap_before_new["reporting_debt"]["has_debt"] is False, "Unexpected debt on legacy idle study")

        # Admit a new attempt on the legacy study -> seamlessly creates report_publication obligation!
        submit_multi_arm(c_new, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "legacy-study",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "new-arm",
                "stages": [{"id": "score", "role": "score", "evaluator_ref": "contract:cpu_eval"}],
            }],
        }, workspace=ws_leg)
        snap_after_new = c_new.status(study_id="legacy-study", detail="full")
        _chk(len(snap_after_new["attempts"]) == 2, "Expected 2 attempts after admitting new-arm")
        _chk(snap_after_new["reporting_debt"]["pending_obligations_count"] == 1, "Expected 1 new report obligation")

        rc_st, st_body = _run_cli(["report", "status", "--study", "legacy-study", "--json"], client=c_new)
        _chk(rc_st == 0 and st_body["reporting_debt"]["has_debt"] is True, f"report status failed: {st_body}")

        rc_rec, rec_body = _run_cli(
            ["report", "record", "--study", "legacy-study", "--version", "1", "--validation-passed", "--json"],
            client=c_new,
        )
        _chk(rc_rec == 0 and rec_body["accepted"] is True, f"Legacy DB report record failed: {rec_body}")
        _chk(len(rt_v272.publications.jobs(rt_v272.namespace_id)) == 1, "Expected publication written on legacy DB")

    # (4) Verify ll serve CLI flags parse cleanly
    parsed_srv = cli._parser().parse_args([
        "serve", "--auto-report-obligations", "--report-max-silence-hours", "2.5",
        "--report-target-ref", "wiki:served-report",
    ])
    _chk(parsed_srv.auto_report_obligations is True, "serve --auto-report-obligations failed")
    _chk(parsed_srv.report_max_silence_hours == pytest.approx(2.5), "serve --report-max-silence-hours failed")
    _chk(parsed_srv.report_target_ref == "wiki:served-report", "serve --report-target-ref failed")


def test_v272_basket1_workspace_timeout_risk_batch_verdict_and_fast_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Basket-1 fixes: /api/health workspace, TIMEOUT_RISK unlatching, --all-pending verdicts, fast finish."""
    state_dir = tmp_path / "state_b1"
    ws = tmp_path / "project_repo"
    scratch_cwd = tmp_path / "scratch_cwd"
    scratch_cwd.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    monkeypatch.delenv("LOOPLAB_WORKSPACE", raising=False)
    monkeypatch.delenv("LOOPLAB_PROJECT_DIR", raising=False)

    # Dynamic CPU evaluator producing PASS on arm-pass/arm-pass2 and FAIL on arm-low
    eval_body = (
        "import json, os, pathlib\n"
        "aid = os.environ.get('LOOPLAB_ATTEMPT_ID', '')\n"
        "val = 0.50 if 'arm-low' in aid else 0.95\n"
        "pathlib.Path(os.environ['LOOPLAB_METRICS_PATH']).write_text(json.dumps({'score': val}))\n"
    )
    _setup_workspace(
        ws,
        eval_script_body=eval_body,
        reporting_doc={
            "schema_version": "looplab.reporting/v1",
            "auto_obligations": True,
            "trigger_on_admitted": True,
            "trigger_on_settled": True,
            "redteam_every_settled_attempts": 4,
            "max_silence_hours": 3.0,
            "target_ref": "wiki:basket1-report",
        },
    )
    (ws / ".looplab" / "gates.yaml").write_text(
        yaml.safe_dump({
            "schema_version": "looplab.gates/v1",
            "default_gate": "main_gate_v1",
            "gates": {
                "main_gate_v1": {
                    "description": "Primary quality gate",
                    "require_valid_measurement": True,
                    "blocks": [{
                        "id": "guardrails",
                        "checks": [{"id": "G01_score", "expr": "metrics.score >= 0.80"}],
                    }],
                },
            },
        }, sort_keys=False),
        encoding="utf-8",
    )
    (ws / "fit_val.py").write_text(
        "import os, pathlib, sys\n"
        "out = pathlib.Path(os.environ['LOOPLAB_OUT_DIR'])\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        "(out / 'val.txt').write_text(sys.argv[1], encoding='utf-8')\n",
        encoding="utf-8",
    )

    # External dataset symlink living inside scratch_cwd (must NOT be misclassified as inside project_repo!)
    ext_data_real = scratch_cwd / "real_dataset"
    ext_data_real.mkdir(parents=True, exist_ok=True)
    ext_symlink = scratch_cwd / "dataset_symlink"
    ext_symlink.symlink_to(ext_data_real)

    ext_recipe = scratch_cwd / "wave_recipe.json"
    ext_recipe.write_text(
        json.dumps({
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "s-b1",
            "eval_contract_id": "cpu_eval",
            "arms": [
                {
                    "arm_id": "arm-pass",
                    "stages": [
                        {
                            "id": "fit",
                            "role": "fit",
                            "argv": ["python3", "fit_val.py", "0.95", "--data", str(ext_symlink)],
                            "resources": {"cpu_cores": 1},
                        },
                        {"id": "score", "role": "score", "needs": ["fit"], "evaluator_ref": "contract:cpu_eval"},
                    ],
                },
                {
                    "arm_id": "arm-pass2",
                    "stages": [
                        {
                            "id": "fit",
                            "role": "fit",
                            "argv": ["python3", "fit_val.py", "0.95", "--data", str(ext_symlink)],
                            "resources": {"cpu_cores": 1},
                        },
                        {"id": "score", "role": "score", "needs": ["fit"], "evaluator_ref": "contract:cpu_eval"},
                    ],
                },
                {
                    "arm_id": "arm-low",
                    "stages": [
                        {
                            "id": "fit",
                            "role": "fit",
                            "argv": ["python3", "fit_val.py", "0.50", "--data", str(ext_symlink)],
                            "resources": {"cpu_cores": 1},
                        },
                        {"id": "score", "role": "score", "needs": ["fit"], "evaluator_ref": "contract:cpu_eval"},
                    ],
                },
            ],
        }),
        encoding="utf-8",
    )

    current_time = [datetime(2026, 12, 30, 9, 0, 0, tzinfo=timezone.utc)]
    sim_inv = SimulatedAcceleratorProvider("nvidia", count=2, cpu_cores=8, ram_mib=32000)

    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, inventory_provider=sim_inv, clock=lambda: current_time[0],
    ) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)

        # (1) Verify GET /api/health returns daemon workspace
        auth = HeaderAuth(owners={"tok-owner": runtime.owner})
        app = runtime.create_http_app(auth=auth)
        with TestClient(app) as http_client:
            r_health = http_client.get("/api/health", headers={"X-LoopLab-Owner": "tok-owner"})
            _chk(r_health.status_code == 200, f"/api/health failed: {r_health.text}")
            _chk(
                r_health.json().get("workspace") == str(ws.resolve()),
                f"Missing workspace in health: {r_health.json()}",
            )

        # Move cwd into scratch_cwd (no .looplab, no .git) and omit --workspace everywhere!
        monkeypatch.chdir(scratch_cwd)

        rc_st, _ = _run_cli(
            ["start", "s-b1", "--preset", "classic-ml-fast", "--contract", "cpu_eval", "--json"],
            client=client,
        )
        _chk(rc_st == 0, "ll start without --workspace failed to resolve daemon workspace")

        rc_doc0, doc0 = _run_cli(["doctor", "--json"], client=client)
        _chk(rc_doc0 == 0, f"ll doctor from scratch_cwd failed: {doc0}")
        pc_chk = next((c for c in doc0["checks"] if c["check"] == "project_config"), None)
        _chk(
            pc_chk is not None and pc_chk.get("config_dir") == str((ws / ".looplab").resolve()),
            f"ll doctor did not auto-resolve daemon .looplab/: {pc_chk}",
        )
        _chk("main_gate_v1" in pc_chk.get("gates", ()), f"ll doctor missed gates.yaml: {pc_chk}")

        # Preview & submit recipe from scratch_cwd with symlink into scratch_cwd -> passes cleanly!
        rc_prev, prev_body = _run_cli(
            ["submit", "--recipe", str(ext_recipe), "--preview", "--json"], client=client,
        )
        _chk(
            rc_prev == 0 and prev_body.get("ready") is True and prev_body.get("errors") == [],
            f"submit --preview failed from scratch_cwd: {prev_body}",
        )

        rc_sub, sub_body = _run_cli(["submit", "--recipe", str(ext_recipe), "--json"], client=client)
        _chk(rc_sub == 0, f"submit --recipe failed from scratch_cwd: {sub_body}")
        aid_pass = sub_body["arms"]["arm-pass"]["response"]["attempt"]["attempt_id"]
        aid_pass2 = sub_body["arms"]["arm-pass2"]["response"]["attempt"]["attempt_id"]
        aid_low = sub_body["arms"]["arm-low"]["response"]["attempt"]["attempt_id"]

        runtime.supervisor._interval = 0.04
        runtime.supervisor.start()
        try:
            client.wait(targets=[aid_pass, aid_pass2, aid_low], timeout_s=20.0)
        finally:
            _chk(runtime.supervisor.stop(timeout_s=5.0), "supervisor stop failed")
        for _ in range(5):
            runtime.supervisor.tick()

        # (2) Fix 3: Batch verdict backfill `ll verdict evaluate --all-pending --record` using default_gate!
        rc_vb, vb_body = _run_cli(["verdict", "evaluate", "--all-pending", "--record", "--json"], client=client)
        _chk(rc_vb == 0, f"verdict evaluate --all-pending --record failed: {vb_body}")
        _chk(vb_body.get("gate_id") == "main_gate_v1", f"Expected default_gate main_gate_v1, got {vb_body}")
        _chk(vb_body.get("recorded_count") == 3, f"Expected 3 verdicts recorded, got {vb_body}")
        _chk(vb_body.get("passed_count") == 2 and vb_body.get("failed_count") == 1, f"Unexpected counts: {vb_body}")

        snap_v = client.status(study_id="s-b1", detail="full")
        by_aid = {a["attempt_id"]: a for a in snap_v["attempts"]}
        _chk(by_aid[aid_pass]["scientific_assessment"] == "GO", f"Expected GO on arm-pass: {by_aid[aid_pass]}")
        _chk(by_aid[aid_pass2]["scientific_assessment"] == "GO", f"Expected GO on arm-pass2: {by_aid[aid_pass2]}")
        _chk(by_aid[aid_low]["scientific_assessment"] == "INCONCLUSIVE", f"Expected INCONCLUSIVE: {by_aid[aid_low]}")

        # (3) Settled unpublished debt exceeding max_silence_hours STILL flags REPORT_STALE!
        current_time[0] += timedelta(hours=3, minutes=20)
        snap_overdue = client.status(study_id="s-b1", detail="full")
        _chk(
            snap_overdue["reporting_debt"]["report_stale"] is True,
            f"Settled unpublished debt >3h must stay REPORT_STALE: {snap_overdue['reporting_debt']}",
        )

        # (4) Fast study close via `ll finish s-b1 --no-require-report` completes immediately & clears debt!
        rc_fin_hold, fin_hold = _run_cli(["finish", "s-b1", "--summary", "Hold check", "--json"], client=client)
        _chk(rc_fin_hold == 0, f"finish failed: {fin_hold}")
        _chk(fin_hold["response"]["study"]["state"] == "DRAINING", "Default finish should hold DRAINING on MUST report")
        _chk(bool(fin_hold["response"].get("pending_report_obligations")), "Expected pending_report_obligations hint")

        rc_fin_fast, fin_fast = _run_cli(
            ["finish", "s-b1", "--no-require-report", "--summary", "Fast close", "--json"], client=client,
        )
        _chk(rc_fin_fast == 0, f"fast finish --no-require-report failed: {fin_fast}")
        _chk(
            fin_fast["response"]["study"]["state"] == "COMPLETED",
            f"Expected COMPLETED after --no-require-report, got {fin_fast}",
        )
        snap_closed = client.status(study_id="s-b1", detail="full")
        _chk(snap_closed["reporting_debt"]["has_debt"] is False, "Cancelled report obligation must clear debt")

        # (5) Fix 2: TIMEOUT_RISK 120s/20-step warmup filter AND explicit unlatching else-branch!
        rc_s2, _ = _run_cli(
            ["start", "s-trisk", "--preset", "classic-ml-fast", "--contract", "cpu_eval", "--json"], client=client,
        )
        _chk(rc_s2 == 0, "start s-trisk failed")
        (ws / "noop_long.py").write_text("print('ok')\n", encoding="utf-8")
        rep_tr = submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "s-trisk",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "arm-tr",
                "stages": [{
                    "id": "fit",
                    "role": "fit",
                    "argv": ["python3", "noop_long.py"],
                    "timeout_s": 54000,
                    "resources": {"cpu_cores": 1},
                }],
            }],
        }, workspace=ws)
        tr_inv = rep_tr["arm-tr"].body["response"]["stages"][0]["invocation_key"]
        tr_aid = rep_tr["arm-tr"].body["response"]["attempt"]["attempt_id"]

        snap_tr0 = runtime.authority.snapshot(d.AuthorityQuery(runtime.namespace_id, "s-trisk"), runtime.owner)
        st_tr = next(s for s in snap_tr0.stages if s.invocation_key == tr_inv)
        plan_tr = runtime.allocator.plan(st_tr.spec.resources, runtime.allocator.inventory(d.PoolRef("local")))
        _chk(isinstance(plan_tr, d.AllocationPlan), "alloc plan failed")
        res_tr = runtime.allocator.reserve(plan_tr, d.ActionKey(d.content_digest(("place", tr_inv))))
        bnd_tr = runtime.isolation.prepare(
            d.BoundaryPlan(
                d.IsolationRequest(d.IsolationContour.L0, (), st_tr.spec.resources),
                tr_inv,
                d.ExecutionFence(snap_tr0.store_incarnation_id, 1),
            ),
            d.ActionKey(d.content_digest(("bnd", tr_inv))),
        )
        att_tr = runtime.isolation.attest(bnd_tr.ref, bnd_tr.nonce)
        gr_tr = runtime.service.grant_stage(
            d.StagePlacement(tr_inv, res_tr, bnd_tr, att_tr, snap_tr0.store_incarnation_id, "gr-tr"),
            runtime.owner,
        )
        tr_fence = gr_tr.response["grant"].fence
        exec_ref = d.ExecutionRef(tr_inv, "pid:9191", "boot-tr")
        runtime.service.observe_stage(
            d.StageUpdate(d.ExecutionObservation(tr_inv, tr_fence, d.StageState.STARTING, ref=exec_ref), "tr-s"),
            runtime.owner,
        )
        runtime.service.observe_stage(
            d.StageUpdate(d.ExecutionObservation(tr_inv, tr_fence, d.StageState.RUNNING, ref=exec_ref), "tr-r"),
            runtime.owner,
        )

        prog_holder: list[dict[str, Any]] = []
        monkeypatch.setattr(
            runtime.supervisor, "_reconcile",
            lambda st: (replace(st, state=d.StageState.RUNNING), 0),
        )
        monkeypatch.setattr(
            runtime.supervisor._stage_files, "read_live_progress",
            lambda st, log_path=None: dict(prog_holder[0]),
        )
        monkeypatch.setattr(runtime.supervisor, "_utcnow", lambda: current_time[0])
        runtime.supervisor._progress_interval_s = 0.0

        # Step 5 (<20 steps and elapsed=15s < 120s) with huge warmup eta_s=155000 -> warmup filter suppresses risk!
        current_time[0] += timedelta(seconds=15)
        prog_holder[:] = [{"stage_id": "fit", "step": 5, "total_steps": 16000, "sec_per_step": 9.7, "eta_s": 155000.0}]
        runtime.supervisor._observe_active(snap_tr0.store_incarnation_id, [])
        att_w = next(
            a for a in client.status(study_id="s-trisk", detail="full")["attempts"] if a["attempt_id"] == tr_aid
        )
        _chk(
            att_w["progress"].get("timeout_risk") is False,
            f"Warmup step 5 must NOT latch timeout_risk: {att_w['progress']}",
        )

        # Step 50 (past warmup!) with high eta_s=60000 (> 0.9 * 53800) -> timeout_risk=True!
        current_time[0] += timedelta(seconds=200)
        prog_holder[:] = [{"stage_id": "fit", "step": 50, "total_steps": 16000, "sec_per_step": 3.8, "eta_s": 60000.0}]
        runtime.supervisor._observe_active(snap_tr0.store_incarnation_id, [])
        att_hi = next(
            a for a in client.status(study_id="s-trisk", detail="full")["attempts"] if a["attempt_id"] == tr_aid
        )
        _chk(
            att_hi["progress"].get("timeout_risk") is True,
            f"Step 50 overrun must set timeout_risk=True: {att_hi['progress']}",
        )

        # Step 100 with healthy eta_s=28000 (<= 0.9 * 53700) -> timeout_risk MUST unlatch back to False!
        current_time[0] += timedelta(seconds=90)
        prog_holder[:] = [{"stage_id": "fit", "step": 100, "total_steps": 16000, "sec_per_step": 1.8, "eta_s": 28000.0}]
        runtime.supervisor._observe_active(snap_tr0.store_incarnation_id, [])
        att_ok = next(
            a for a in client.status(study_id="s-trisk", detail="full")["attempts"] if a["attempt_id"] == tr_aid
        )
        _chk(
            att_ok["progress"].get("timeout_risk") is False,
            f"Healthy ETA failed to unlatch timeout_risk! {att_ok['progress']}",
        )
        _chk(
            att_ok["progress"].get("recommended_timeout_s") is None,
            f"Stale recommended_timeout_s remained: {att_ok['progress']}",
        )
        _chk(
            att_ok["progress"].get("projected_overrun_s") == 0.0,
            f"Stale projected_overrun_s remained: {att_ok['progress']}",
        )
