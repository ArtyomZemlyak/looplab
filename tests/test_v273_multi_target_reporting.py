"""LoopLab v2.7.3 multi-target reporting router & per-target freshness tests (strictly CPU-only, python -O safe)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import time
from typing import Any

import pytest
import yaml

from looplab import __version__
from looplab.adapters.compute.accelerators import SimulatedAcceleratorProvider
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.sdk import LoopLabClient
from looplab.core.policy import REPORT_PUBLICATION_KIND, compute_reporting_debt, resolve_report_targets
from looplab.protocol import dto as d
from looplab.protocol.errors import ProtocolError
from looplab.runtime.multi_arm import RECIPE_SCHEMA_V23, submit_multi_arm
from looplab.runtime.project_config import (
    compute_closure_digest,
    load_project_reporting,
    resolve_report_targets as resolve_report_targets_cfg,
)


def _chk(cond: bool, msg: str = "") -> None:
    if not cond:
        raise AssertionError(msg or "v2.7.3 check failed")


def _run_cli(args: list[str], *, client: LoopLabClient | None = None) -> tuple[int, Any]:
    buf = io.StringIO()
    rc = cli.main(args, client=client, stdout=buf)
    raw = buf.getvalue().strip()
    if "--json" in args:
        return rc, json.loads(raw) if raw else {}
    return rc, raw


def _setup_workspace(ws: Path, reporting_doc: dict[str, Any]) -> None:
    ws.mkdir(parents=True, exist_ok=True)
    cfg_dir = ws / ".looplab"
    cfg_dir.mkdir(parents=True, exist_ok=True)

    ev_script = ws / "eval_cpu.py"
    ev_script.write_text(
        "import json, os\nopen(os.environ['LOOPLAB_METRICS_PATH'], 'w').write(json.dumps({'score': 0.92}))\n",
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
    (cfg_dir / "reporting.yaml").write_text(
        yaml.safe_dump(reporting_doc, sort_keys=False),
        encoding="utf-8",
    )


def _drive_until_settled(runtime: Any, *, max_ticks: int = 120) -> None:
    for _ in range(max_ticks):
        runtime.supervisor.tick()
        snap = runtime.service.authority.snapshot(d.AuthorityQuery(runtime.owner.namespace_id), runtime.owner)
        if snap.attempts and all(
            a.state in {d.AttemptState.SUCCEEDED, d.AttemptState.FAILED, d.AttemptState.CANCELLED}
            for a in snap.attempts
        ):
            break
        time.sleep(0.02)


def test_v273_resolve_report_targets_unit_and_yaml_validation(tmp_path: Path) -> None:
    """Pure deterministic routing tests: legacy, multi-match, dual-match, default fallback, and YAML validation."""
    _chk(__version__ in {"2.7.3", "2.8.0"}, f"Expected version 2.7.3/2.8.0, got {__version__}")
    _chk(resolve_report_targets is resolve_report_targets_cfg, "Re-export mismatch")

    # 1. Legacy single target_ref
    legacy_cfg = {
        "schema_version": "looplab.reporting/v1",
        "auto_obligations": True,
        "target_ref": "wiki:legacy-page",
        "max_silence_hours": 4.0,
        "validator_cmd": ["python3", "check.py", "--target", "{target_ref}"],
    }
    res_legacy = resolve_report_targets(legacy_cfg, "study-any", "arm-any")
    _chk(len(res_legacy) == 1, f"Expected 1 legacy target, got {res_legacy}")
    _chk(res_legacy[0]["target_ref"] == "wiki:legacy-page", f"Wrong legacy ref: {res_legacy}")
    _chk(res_legacy[0]["connector_id"] == "wiki", f"Wrong connector: {res_legacy}")
    _chk(res_legacy[0]["max_silence_hours"] == 4.0, f"Wrong silence: {res_legacy}")

    # 2. Multi-target routing with per-target overrides
    multi_cfg = {
        "schema_version": "looplab.reporting/v1",
        "auto_obligations": True,
        "target_ref": "wiki:page-alpha",
        "max_silence_hours": 3.0,
        "validator_cmd": ["python3", "base_check.py"],
        "targets": [
            {
                "id": "track_alpha",
                "target_ref": "wiki:page-alpha",
                "default": True,
                "max_silence_hours": 3.0,
                "match_study_globs": ["*track-a*", "*wave1*"],
                "match_arm_globs": ["*arm-a*", "*exp10*"],
                "match_tags": ["alpha"],
            },
            {
                "id": "track_beta",
                "target_ref": "doc:page-beta",
                "default": False,
                "max_silence_hours": 1.5,
                "validator_cmd": ["python3", "beta_check.py"],
                "match_study_globs": ["*track-b*", "*wave2*"],
                "match_arm_globs": ["*arm-b*", "*exp20*"],
                "match_tags": ["beta", "dual"],
            },
        ],
    }

    # Study glob match -> alpha only
    r_a = resolve_report_targets(multi_cfg, "study-wave1-run", "baseline")
    _chk([t["target_ref"] for t in r_a] == ["wiki:page-alpha"], f"Expected alpha only: {r_a}")

    # Arm glob match -> beta only with per-target overrides
    r_b = resolve_report_targets(multi_cfg, "study-general", "exp20-candidate")
    _chk([t["target_ref"] for t in r_b] == ["doc:page-beta"], f"Expected beta only: {r_b}")
    _chk(r_b[0]["connector_id"] == "doc", f"Expected connector 'doc', got {r_b[0]['connector_id']}")
    _chk(r_b[0]["max_silence_hours"] == 1.5, f"Expected override 1.5h, got {r_b[0]['max_silence_hours']}")
    _chk(r_b[0]["validator_cmd"] == ["python3", "beta_check.py"], f"Expected beta validator_cmd: {r_b[0]}")

    # Single attempt matching BOTH targets (study matches alpha, tag matches beta)
    r_both = resolve_report_targets(multi_cfg, "study-track-a", "exp10-hybrid", tags=("dual",))
    _chk(
        [t["target_ref"] for t in r_both] == ["wiki:page-alpha", "doc:page-beta"],
        f"Expected both targets, got {r_both}",
    )

    # No match -> fallback to default: true (alpha)
    r_def = resolve_report_targets(multi_cfg, "unmatched-study", "unmatched-arm", tags=("other",))
    _chk([t["target_ref"] for t in r_def] == ["wiki:page-alpha"], f"Expected default fallback: {r_def}")
    _chk(r_def[0]["matched_by"] == ["default"], f"Expected default reason: {r_def}")

    # No default: true declared -> fallback to first target
    no_def_cfg = {
        "targets": [
            {"id": "first", "target_ref": "wiki:first", "match_arm_globs": ["*only-first*"]},
            {"id": "second", "target_ref": "wiki:second", "match_arm_globs": ["*only-second*"]},
        ],
    }
    r_first = resolve_report_targets(no_def_cfg, "s-other", "arm-other")
    _chk([t["target_ref"] for t in r_first] == ["wiki:first"], f"Expected first target fallback: {r_first}")

    # YAML validation via load_project_reporting
    ws = tmp_path / "ws-yaml"
    cfg_dir = ws / ".looplab"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "reporting.yaml").write_text(yaml.safe_dump(multi_cfg, sort_keys=False), encoding="utf-8")
    loaded = load_project_reporting(ws)
    _chk(isinstance(loaded.get("targets"), list) and len(loaded["targets"]) == 2, f"Bad loaded config: {loaded}")

    # Invalid duplicate id raises ProtocolError
    bad_cfg = {
        "schema_version": "looplab.reporting/v1",
        "targets": [
            {"id": "dup", "target_ref": "wiki:1"},
            {"id": "dup", "target_ref": "wiki:2"},
        ],
    }
    (cfg_dir / "reporting.yaml").write_text(yaml.safe_dump(bad_cfg, sort_keys=False), encoding="utf-8")
    with pytest.raises(ProtocolError):
        load_project_reporting(ws)


def test_v273_parallel_two_targets_and_selective_record_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two parallel attempts route to 2 independent targets; closing target A leaves target B open."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    _setup_workspace(ws, {
        "schema_version": "looplab.reporting/v1",
        "auto_obligations": True,
        "target_ref": "wiki:page-alpha",
        "max_silence_hours": 3.0,
        "targets": [
            {
                "id": "track_alpha",
                "target_ref": "wiki:page-alpha",
                "default": True,
                "max_silence_hours": 3.0,
                "match_arm_globs": ["*exp10*"],
                "match_tags": ["alpha"],
            },
            {
                "id": "track_beta",
                "target_ref": "wiki:page-beta",
                "default": False,
                "max_silence_hours": 3.0,
                "match_arm_globs": ["*exp20*"],
                "match_tags": ["beta"],
            },
        ],
    })
    (ws / "fit_ok.py").write_text("print('fit ok')\n", encoding="utf-8")

    sim_inv = SimulatedAcceleratorProvider("nvidia", count=2, cpu_cores=8, ram_mib=32000)
    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, inventory_provider=sim_inv,
    ) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(
            ["start", "study-mixed", "--preset", "classic-ml-fast", "--contract", "cpu_eval",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc == 0, "start study-mixed failed")

        # Submit 2 arms in the SAME study: exp10 -> alpha, exp20 -> beta
        submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "study-mixed",
            "eval_contract_id": "cpu_eval",
            "arms": [
                {
                    "arm_id": "exp10-alpha",
                    "stages": [
                        {"stage_id": "train", "role": "train", "argv": ["python3", "fit_ok.py"],
                         "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0}},
                        {"stage_id": "score", "role": "score", "needs": ["train"],
                         "evaluator_ref": "contract:cpu_eval",
                         "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0}},
                    ],
                },
                {
                    "arm_id": "exp20-beta",
                    "start_parked": True,
                    "stages": [
                        {"stage_id": "train", "role": "train", "argv": ["python3", "fit_ok.py"],
                         "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0}},
                    ],
                },
            ],
        }, workspace=ws)

        snap_after_admit = client.status(study_id="study-mixed", detail="full")
        rep_obs = [
            o for o in snap_after_admit["obligations"]
            if o["kind"] == REPORT_PUBLICATION_KIND and o["state"] == "PENDING"
        ]
        _chk(len(rep_obs) == 2, f"Expected 2 independent report obligations, got {len(rep_obs)}: {rep_obs}")
        obs_by_target = {o["envelope"]["context"]["target_ref"]: o for o in rep_obs}
        _chk(set(obs_by_target) == {"wiki:page-alpha", "wiki:page-beta"}, f"Wrong targets: {obs_by_target}")
        _chk(
            obs_by_target["wiki:page-alpha"]["coalesce_key"] != obs_by_target["wiki:page-beta"]["coalesce_key"],
            "Distinct targets must have distinct coalesce_keys",
        )
        _chk(
            len(obs_by_target["wiki:page-alpha"]["envelope"]["context"]["admitted_attempt_ids"]) == 1
            and "exp10-alpha" in obs_by_target["wiki:page-alpha"]["envelope"]["context"]["admitted_attempt_ids"][0],
            f"Alpha obligation got wrong attempts: {obs_by_target['wiki:page-alpha']}",
        )
        _chk(
            len(obs_by_target["wiki:page-beta"]["envelope"]["context"]["admitted_attempt_ids"]) == 1
            and "exp20-beta" in obs_by_target["wiki:page-beta"]["envelope"]["context"]["admitted_attempt_ids"][0],
            f"Beta obligation got wrong attempts: {obs_by_target['wiki:page-beta']}",
        )

        # Let exp10-alpha run and settle (exp20-beta stays parked)
        for _ in range(120):
            runtime.supervisor.tick()
            st = client.status(study_id="study-mixed", detail="full")
            a1 = next(a for a in st["attempts"] if a["attempt_id"].startswith("exp10-alpha"))
            if a1["state"] in {"SUCCEEDED", "FAILED"}:
                break
            time.sleep(0.02)
        st_settled = client.status(study_id="study-mixed", detail="full")
        a1_final = next(a for a in st_settled["attempts"] if a["attempt_id"].startswith("exp10-alpha"))
        _chk(a1_final["state"] == "SUCCEEDED", f"exp10-alpha did not succeed: {a1_final['state']}")
        obs_after = {
            o["envelope"]["context"]["target_ref"]: o
            for o in st_settled["obligations"]
            if o["kind"] == REPORT_PUBLICATION_KIND and o["state"] == "PENDING"
        }
        _chk(obs_after["wiki:page-alpha"]["priority_class"] == "must", "Settled alpha must upgrade to MUST")
        _chk(obs_after["wiki:page-beta"]["priority_class"] == "should", "Parked beta must remain SHOULD")

        # Omitting --target-ref when 2 targets are open must fail-closed (avoid accidentally closing beta!)
        rc_amb, _ = _run_cli(
            ["report", "record", "--study", "study-mixed", "--version", "10", "--validation-passed",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc_amb != 0, "Expected failure when multiple open targets exist and --target-ref is omitted")

        # Close ONLY wiki:page-alpha via --target-ref
        rc_rec, rec_body = _run_cli(
            ["report", "record", "--study", "study-mixed", "--target-ref", "wiki:page-alpha",
             "--version", "10", "--validation-passed", "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc_rec == 0 and rec_body.get("accepted") is True, f"record alpha failed: {rec_body}")
        _chk(len(rec_body["closed_obligations"]) == 1, f"Expected 1 closed ob: {rec_body}")

        # Verify alpha is SATISFIED/FRESH while beta is STILL PENDING/DEBT!
        st_post = client.status(study_id="study-mixed", detail="full")
        debt = st_post["reporting_debt"]
        _chk(debt["by_target"]["wiki:page-alpha"]["status"] == "FRESH", f"Alpha should be FRESH: {debt}")
        _chk(debt["by_target"]["wiki:page-alpha"]["pending_obligations_count"] == 0, f"Alpha debt not 0: {debt}")
        _chk(debt["by_target"]["wiki:page-beta"]["status"] == "DEBT", f"Beta must remain DEBT: {debt}")
        _chk(debt["by_target"]["wiki:page-beta"]["pending_obligations_count"] == 1, f"Beta ob closed!: {debt}")
        _chk(
            set(debt["active_targets"]) == {"wiki:page-alpha", "wiki:page-beta"},
            f"active_targets missing entries: {debt['active_targets']}",
        )

        # Verify ll status --table and ll doctor --json show both targets cleanly
        rc_tbl, tbl_out = _run_cli(["status", "--table"], client=client)
        _chk(rc_tbl == 0, "status --table failed")
        _chk("wiki:page-alpha" in tbl_out and "wiki:page-beta" in tbl_out, f"Table missing targets:\n{tbl_out}")
        _chk("FRESH" in tbl_out and "DEBT" in tbl_out, f"Table missing per-target statuses:\n{tbl_out}")

        rc_doc, doc_body = _run_cli(
            ["doctor", "--workspace", str(ws), "--state-dir", str(state_dir), "--json"],
            client=client,
        )
        _chk(rc_doc == 0, f"doctor failed: {doc_body}")
        rep_chk = next(c for c in doc_body["checks"] if c["check"] == "reporting_freshness")
        _chk(
            set(rep_chk["active_targets"]) == {"wiki:page-alpha", "wiki:page-beta"},
            f"doctor missing active_targets: {rep_chk}",
        )
        _chk(rep_chk["by_target"]["wiki:page-alpha"]["status"] == "FRESH", f"doctor alpha status wrong: {rep_chk}")
        _chk(rep_chk["by_target"]["wiki:page-beta"]["status"] == "DEBT", f"doctor beta status wrong: {rep_chk}")


def test_v273_single_attempt_dual_target_and_default_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One attempt matching 2 targets creates/updates both obligations; unmatched attempt falls back to default."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    _setup_workspace(ws, {
        "schema_version": "looplab.reporting/v1",
        "auto_obligations": True,
        "max_silence_hours": 3.0,
        "targets": [
            {
                "id": "track_a",
                "target_ref": "wiki:page-a",
                "default": True,
                "match_study_globs": ["*study-dual*"],
            },
            {
                "id": "track_b",
                "target_ref": "wiki:page-b",
                "default": False,
                "match_arm_globs": ["*cross-track*"],
            },
        ],
    })
    (ws / "fit_ok.py").write_text("print('ok')\n", encoding="utf-8")

    sim_inv = SimulatedAcceleratorProvider("nvidia", count=2, cpu_cores=8, ram_mib=32000)
    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, inventory_provider=sim_inv,
    ) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        for sid in ("study-dual", "study-unmatched"):
            rc, _ = _run_cli(
                ["start", sid, "--preset", "classic-ml-fast", "--contract", "cpu_eval",
                 "--workspace", str(ws), "--json"],
                client=client,
            )
            _chk(rc == 0, f"start {sid} failed")

        # 1 attempt matching BOTH track_a (study glob) and track_b (arm glob)
        submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "study-dual",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "cross-track-arm",
                "stages": [{
                    "stage_id": "train", "role": "train", "argv": ["python3", "fit_ok.py"],
                    "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0},
                }],
            }],
        }, workspace=ws)

        # 1 attempt matching NEITHER -> falls back to default: true (wiki:page-a)
        submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "study-unmatched",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "plain-arm",
                "stages": [{
                    "stage_id": "train", "role": "train", "argv": ["python3", "fit_ok.py"],
                    "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0},
                }],
            }],
        }, workspace=ws)

        _drive_until_settled(runtime)

        st_dual = client.status(study_id="study-dual", detail="full")
        dual_obs = [
            o for o in st_dual["obligations"]
            if o["kind"] == REPORT_PUBLICATION_KIND and o["state"] == "PENDING"
        ]
        _chk(len(dual_obs) == 2, f"Expected 2 dual-routed obligations, got {len(dual_obs)}")
        _chk(
            {o["envelope"]["context"]["target_ref"] for o in dual_obs} == {"wiki:page-a", "wiki:page-b"},
            f"Dual targets mismatch: {dual_obs}",
        )
        _chk(all(o["priority_class"] == "must" for o in dual_obs), "Both dual obligations must upgrade to MUST on settle")

        st_unm = client.status(study_id="study-unmatched", detail="full")
        unm_obs = [
            o for o in st_unm["obligations"]
            if o["kind"] == REPORT_PUBLICATION_KIND and o["state"] == "PENDING"
        ]
        _chk(len(unm_obs) == 1, f"Expected 1 fallback obligation, got {len(unm_obs)}")
        _chk(
            unm_obs[0]["envelope"]["context"]["target_ref"] == "wiki:page-a",
            f"Fallback must route to default target wiki:page-a, got {unm_obs[0]}",
        )


def test_v273_independent_report_stale_per_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Target A published recently stays FRESH while Target B exceeds max_silence_hours and triggers REPORT_STALE."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    _setup_workspace(ws, {
        "schema_version": "looplab.reporting/v1",
        "auto_obligations": True,
        "max_silence_hours": 3.0,
        "targets": [
            {
                "id": "page_a",
                "target_ref": "wiki:page-a",
                "default": True,
                "max_silence_hours": 3.0,
                "match_arm_globs": ["*arm-a*"],
            },
            {
                "id": "page_b",
                "target_ref": "wiki:page-b",
                "default": False,
                "max_silence_hours": 1.5,
                "match_arm_globs": ["*arm-b*"],
            },
        ],
    })
    (ws / "fit_ok.py").write_text("print('ok')\n", encoding="utf-8")

    sim_inv = SimulatedAcceleratorProvider("nvidia", count=2, cpu_cores=8, ram_mib=32000)
    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, inventory_provider=sim_inv,
    ) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(
            ["start", "study-stale", "--preset", "classic-ml-fast", "--contract", "cpu_eval",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc == 0, "start study-stale failed")

        # Submit 2 parked arms so their obligations open cleanly at t=0
        submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "study-stale",
            "eval_contract_id": "cpu_eval",
            "arms": [
                {
                    "arm_id": "arm-a-run",
                    "start_parked": True,
                    "stages": [{
                        "stage_id": "train", "role": "train", "argv": ["python3", "fit_ok.py"],
                        "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0},
                    }],
                },
                {
                    "arm_id": "arm-b-run",
                    "start_parked": True,
                    "stages": [{
                        "stage_id": "train", "role": "train", "argv": ["python3", "fit_ok.py"],
                        "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0},
                    }],
                },
            ],
        }, workspace=ws)

        # Record a fresh publication for wiki:page-a ONLY!
        rc_a, _ = _run_cli(
            ["report", "record", "--study", "study-stale", "--target-ref", "wiki:page-a",
             "--version", "1", "--validation-passed", "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc_a == 0, "record page-a failed")

        # Advance service/authority clock by 2.0h:
        # - page-a: published 2.0h ago < 3.0h AND closed -> FRESH
        # - page-b: never published, opened 2.0h ago >= 1.5h -> REPORT_STALE!
        future_now = datetime.now(timezone.utc) + timedelta(hours=2.0)
        monkeypatch.setattr(runtime.service, "_authority_now", lambda: future_now)

        snap_now = runtime.service.authority.snapshot(d.AuthorityQuery(runtime.owner.namespace_id), runtime.owner)
        debt = compute_reporting_debt(
            snap_now,
            reporting_config=runtime.service._reporting_config,
            now_utc=future_now,
        )
        _chk(debt["report_stale"] is True, f"Expected overall report_stale=True: {debt}")
        _chk(debt["by_target"]["wiki:page-a"]["status"] == "FRESH", f"page-a must be FRESH: {debt['by_target']}")
        _chk(debt["by_target"]["wiki:page-a"]["report_stale"] is False, f"page-a must not be stale: {debt['by_target']}")
        _chk(debt["by_target"]["wiki:page-b"]["status"] == "REPORT_STALE", f"page-b must be REPORT_STALE: {debt['by_target']}")
        _chk(debt["by_target"]["wiki:page-b"]["report_stale"] is True, f"page-b must be stale: {debt['by_target']}")
        _chk(debt["stale_targets"] == ["wiki:page-b"], f"Expected only page-b stale: {debt['stale_targets']}")

        # Drive ensure_stale_report_obligations at future_now: ONLY page-b should get marked report_stale=True / MUST
        monkeypatch.setattr(runtime.service.authority, "_clock", lambda: future_now)
        stale_obs = runtime.service.ensure_stale_report_obligations(runtime.owner)
        _chk(len(stale_obs) == 1, f"Expected exactly 1 stale ob updated, got {len(stale_obs)}")
        _chk(stale_obs[0].envelope.context["target_ref"] == "wiki:page-b", f"Wrong target marked stale: {stale_obs[0]}")
        _chk(stale_obs[0].envelope.context["report_stale"] is True, "page-b ob must be marked report_stale=True")
        _chk(stale_obs[0].priority_class == d.PriorityClass.MUST, "page-b ob must be escalated to MUST")

        # Verify ll doctor reports per-target stale warning cleanly
        rc_doc, doc_body = _run_cli(
            ["doctor", "--workspace", str(ws), "--state-dir", str(state_dir), "--json"],
            client=client,
        )
        _chk(rc_doc == 0, f"doctor failed: {doc_body}")
        rep_chk = next(c for c in doc_body["checks"] if c["check"] == "reporting_freshness")
        _chk(rep_chk["stale_targets"] == ["wiki:page-b"], f"doctor stale_targets mismatch: {rep_chk}")
        _chk(
            any("REPORT_STALE [wiki:page-b]" in w for w in doc_body["warnings"]),
            f"Expected per-target REPORT_STALE warning in doctor: {doc_body['warnings']}",
        )
        _chk(
            not any("wiki:page-a" in w and "REPORT_STALE" in w for w in doc_body["warnings"]),
            f"Fresh page-a must NOT trigger REPORT_STALE warning: {doc_body['warnings']}",
        )


def test_v273_legacy_single_target_backward_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """100% backward compatibility with single target_ref (no targets: key) and record without --target-ref."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    _setup_workspace(ws, {
        "schema_version": "looplab.reporting/v1",
        "auto_obligations": True,
        "target_ref": "wiki:single-legacy",
        "max_silence_hours": 3.0,
    })
    (ws / "fit_ok.py").write_text("print('ok')\n", encoding="utf-8")

    sim_inv = SimulatedAcceleratorProvider("nvidia", count=2, cpu_cores=8, ram_mib=32000)
    with build_local_runtime(
        state_dir, volatile_demo=True, workspace=ws, inventory_provider=sim_inv,
    ) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        rc, _ = _run_cli(
            ["start", "study-legacy", "--preset", "classic-ml-fast", "--contract", "cpu_eval",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc == 0, "start study-legacy failed")
        submit_multi_arm(client, {
            "schema_version": RECIPE_SCHEMA_V23,
            "study_id": "study-legacy",
            "eval_contract_id": "cpu_eval",
            "arms": [{
                "arm_id": "arm-1",
                "stages": [{
                    "stage_id": "train", "role": "train", "argv": ["python3", "fit_ok.py"],
                    "resources": {"cpu_cores": 1, "ram_mib": 256, "accelerator_count": 0},
                }],
            }],
        }, workspace=ws)
        _drive_until_settled(runtime)

        # Record WITHOUT --target-ref works seamlessly as in v2.7.2!
        rc_rec, rec_body = _run_cli(
            ["report", "record", "--study", "study-legacy", "--version", "5", "--validation-passed",
             "--workspace", str(ws), "--json"],
            client=client,
        )
        _chk(rc_rec == 0 and rec_body.get("accepted") is True, f"Legacy record failed: {rec_body}")
        _chk(rec_body["target_ref"] == "wiki:single-legacy", f"Wrong legacy target_ref: {rec_body}")
        st = client.status(study_id="study-legacy", detail="full")
        _chk(st["reporting_debt"]["status"] == "FRESH", f"Legacy study should be FRESH: {st['reporting_debt']}")
