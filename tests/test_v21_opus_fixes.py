"""Domain-agnostic regression tests for LoopLab v2.1 runtime, CLI cancel, and Agent UX (CPU-only)."""

from __future__ import annotations

import ast
from io import StringIO
import json
from pathlib import Path
from time import monotonic, sleep

import pytest

import looplab
from looplab.adapters.compute.accelerators import AcceleratorVendor, SimulatedAcceleratorProvider
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.sdk import LoopLabClient
from looplab.protocol import dto as d


def _simulated_four_gpu_inventory() -> SimulatedAcceleratorProvider:
    return SimulatedAcceleratorProvider(
        AcceleratorVendor.NVIDIA_GPU,
        4,
        model="SIM-GPU-80G",
        memory_mib=80 * 1024,
        cpu_cores=32,
        ram_mib=256 * 1024,
        cpu_only_bindings=True,
    )


def test_zero_assert_statements_in_looplab_package() -> None:
    root = Path(looplab.__file__).resolve().parent
    offenders: list[str] = []
    for py_file in sorted(root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                offenders.append(f"{py_file.relative_to(root)}:{node.lineno}")
    assert offenders == []


def test_p0_6_7_8_and_agent_ux_end_to_end(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    state = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "README.md").write_text("demo\n", encoding="utf-8")
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state))
    monkeypatch.chdir(ws)

    def run_cli(*args: str, client: LoopLabClient | None = None, expect_rc: int = 0) -> dict:
        buf = StringIO()
        rc = cli.main(["--json", *args], client=client, stdout=buf)
        body = json.loads(buf.getvalue())
        assert rc == expect_rc, body
        return body

    # 1. Cold error hint when daemon is not running + ll guide --json works offline
    offline = run_cli("status", "demo", expect_rc=1)
    assert "hint" in offline and "ll serve" in offline["hint"]
    guide_offline = run_cli("guide")
    assert guide_offline["connection"]["reachable"] is False
    assert len(guide_offline["packs"]) >= 1

    with build_local_runtime(
        state, volatile_demo=True, inventory_provider=_simulated_four_gpu_inventory(),
    ) as runtime:
        runtime.supervisor.start()
        client = LoopLabClient(runtime.service, runtime.owner)

        guide_online = run_cli("guide", client=client)
        assert guide_online["connection"]["reachable"] is True

        # 2. Unknown study error includes hint to run ll start / ll status
        no_study = run_cli("run", "--study-id", "missing", "--cmd", "true", client=client, expect_rc=1)
        assert "hint" in no_study and "ll start" in no_study["hint"]

        # 3. Start study with exploratory contract
        run_cli(
            "start",
            "--request",
            json.dumps({
                "create_spec": {"study_id": "ux", "task_key": "recsys"},
                "domain": "recsys",
                "protocol": {
                    "eval_contracts": [
                        {"eval_contract_id": "open", "closure_sha256": "open", "release_id": "dev", "endpoint": "pr20"}
                    ]
                },
            }),
            client=client,
        )

        # 4. Workspace safety guard refuses implicit shared root (/tmp) before walking sockets
        monkeypatch.chdir("/tmp")
        bad_ws = run_cli("run", "--study-id", "ux", "--cmd", "true", client=client, expect_rc=1)
        assert "--workspace" in bad_ws["message"]
        monkeypatch.chdir(ws)

        # 5. Managed `ll run --gpus 2 --gpu-indices 2,3` allocates GPUs 2,3 and ingests $LOOPLAB_METRICS_PATH!
        ctrl = run_cli(
            "run",
            "--study-id",
            "ux",
            "--idempotency-key",
            "ctrl_base_12345",
            "--gpus",
            "2",
            "--gpu-indices",
            "2,3",
            "--cmd",
            'test "$LOOPLAB_GPU_INDICES" = "2,3" && printf \'{"pr20":0.400}\' > "$LOOPLAB_METRICS_PATH"',
            client=client,
        )
        assert ctrl["state"] == "SUCCEEDED"
        assert ctrl["metrics"] == {"pr20": 0.4}
        assert ctrl["measurement_validity"] == "UNVERIFIED_SELF_REPORTED"

        # 6. Child run using 8-char prefix for --from and --vs computes metric_delta in ll lineage!
        cand = run_cli(
            "run",
            "--study-id",
            "ux",
            "--idempotency-key",
            "cand_spoke_67890",
            "--from",
            "ctrl_bas",
            "--vs",
            "ctrl_bas",
            "--cmd",
            'printf \'{"pr20":0.425}\' > "$LOOPLAB_OUT_DIR/metrics.json"',
            client=client,
        )
        assert cand["state"] == "SUCCEEDED"
        assert cand["metrics"] == {"pr20": 0.425}

        lin = run_cli("lineage", "--study", "ux", client=client)
        nodes = {n["id"]: n for n in lin["nodes"] if n["kind"] == "attempt"}
        assert nodes["cand_spoke_67890"]["metric_delta"] == pytest.approx(0.025)

        # 7. Failed managed run surfaces log_path and log_tail immediately!
        failed = run_cli(
            "run",
            "--study-id",
            "ux",
            "--cmd",
            'echo "BOOM_SPECIFIC_DIAGNOSTIC" >&2; exit 9',
            client=client,
            expect_rc=1,
        )
        assert failed["stages"]["train"]["exit_code"] == 9
        assert "BOOM_SPECIFIC_DIAGNOSTIC" in failed["stages"]["train"]["log_tail"]
        assert Path(failed["stages"]["train"]["log_path"]).is_file()

        # 8. Read-only `ll adopt` on a chmod 0500 directory + `ll verdict` with 8-char prefix!
        ro_dir = tmp_path / "readonly_past_run"
        ro_dir.mkdir()
        (ro_dir / "metrics.json").write_text('{"pr20": 0.415}', encoding="utf-8")
        ro_dir.chmod(0o500)
        try:
            adopted = run_cli("adopt", str(ro_dir), "--study-id", "ux", "--vs", "ctrl_bas", client=client)
            adopted_id = adopted["submission"]["response"]["attempt"]["attempt_id"]
            adopted_prefix = adopted_id.removeprefix("observed-")[:10]

            v1 = run_cli(
                "verdict",
                "cand_spo",
                "--study",
                "ux",
                "--decision",
                "GO",
                "--impl",
                "CLEAN",
                "--summary",
                "Managed spoke +2.5pp",
                client=client,
            )
            assert v1["response"]["attempt"]["scientific_assessment"] == "GO"

            v2 = run_cli(
                "verdict",
                adopted_prefix,
                "--study",
                "ux",
                "--decision",
                "PIVOT",
                "--impl",
                "CLEAN",
                "--summary",
                "Adopted baseline reference",
                client=client,
            )
            assert v2["response"]["attempt"]["scientific_assessment"] == "INCONCLUSIVE"
        finally:
            ro_dir.chmod(0o700)

        # 9. `ll amend --plan ... --preview` works without --reason!
        preview = run_cli(
            "amend",
            "--study",
            "ux",
            "--plan",
            '{"strategy":{"selection_notes":"preview ok"}}',
            "--preview",
            client=client,
        )
        assert preview["preview"] is True

        # 10. `ll cancel` terminates a live RUNNING GPU job and frees all leased GPUs!
        started_flag = tmp_path / "live_gpu_started"
        live = run_cli(
            "run",
            "--study-id",
            "ux",
            "--idempotency-key",
            "live_gpu_job_9999",
            "--gpus",
            "2",
            "--no-wait",
            "--cmd",
            f'touch "{started_flag}"; sleep 120',
            client=client,
        )
        assert live["attempt_id"] == "live_gpu_job_9999"
        deadline = monotonic() + 10.0
        while monotonic() < deadline and not started_flag.exists():
            sleep(0.05)
        assert started_flag.exists()

        cancelled = run_cli(
            "cancel",
            "live_gpu",
            "--study",
            "ux",
            "--reason",
            "Abort test run and free GPUs",
            client=client,
        )
        assert cancelled["attempt_id"] == "live_gpu_job_9999"
        assert cancelled["state"] == "CANCELLED"
        assert cancelled["stages"]["train"]["state"] == "CANCELLED"
        inv_after = runtime.allocator.inventory(d.PoolRef("local"))
        assert not any(r.get("busy") for r in inv_after.resources)
