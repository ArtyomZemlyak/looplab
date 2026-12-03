"""Zero-rewrite execution of an existing command as an external attempt."""
from __future__ import annotations

import json
import math
from pathlib import Path

import typer

from looplab.cli import CliRefusal, app
from looplab.harness.external_attempts import wrap_command


def _json_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("nonfinite JSON number")
    return result


def _read_json_object(value: str, option: str, *, file: bool = True) -> dict:
    try:
        raw = Path(value).read_text(encoding="utf-8") if file else value
        result = json.loads(raw, parse_float=_json_float, parse_constant=_json_float)
        pending = [result]
        while pending:
            item = pending.pop()
            if isinstance(item, str):
                item.encode("utf-8")
            elif isinstance(item, dict):
                pending.extend(item)
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
    except OSError as exc:
        raise CliRefusal(f"{option}: could not read {value}: {exc.strerror}") from None
    except (ValueError, RecursionError):
        raise CliRefusal(f"{option}: expected a valid UTF-8 JSON object") from None
    if not isinstance(result, dict):
        raise CliRefusal(f"{option}: expected a JSON object")
    return result


def _seconds(value: float, option: str, *, allow_zero: bool = False) -> None:
    if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
        bound = "non-negative" if allow_zero else "positive"
        raise CliRefusal(f"{option} must be finite and {bound}")


@app.command(context_settings={"allow_interspersed_args": False})
def wrap(
    name: str = typer.Option("", "--name", help="Safe external-attempt slug."),
    gpus: str = typer.Option("auto:0", "--gpus", help="auto:N, all, or ordinal/UUID selectors."),
    profile: str = typer.Option("default", "--profile",
                                help="default, agent-minimal, cpu, gpu-smoke, or a JSON profile."),
    idempotency_key: str = typer.Option("", "--idempotency-key",
                                        help="Retry this exact invocation without spawning twice."),
    run_root: str = typer.Option("runs", "--run-root", help="Directory for external receipts."),
    launch_inputs: str = typer.Option(
        "", "--launch-inputs", help="JSON file of launch content, resources and score policy."),
    admission_registry: str = typer.Option("", "--admission-registry",
                                           help="JSON Bug Registry and Kill-List checked before lease."),
    stage: str = typer.Option("fit", "--stage", help="Target stage role for pre-lease bug checks."),
    campaign_dir: str = typer.Option("", "--campaign-dir",
                                     help="Campaign directory enabling RBAC, budget ledger, and release dispatch."),
    campaign_mode: str = typer.Option(
        "direct",
        "--campaign-mode",
        help="Campaign action when --campaign-dir is set: direct, enqueue, dispatch, reconcile, or snapshot.",
    ),
    role_token_env: str = typer.Option(
        "LOOPLAB_CAMPAIGN_TOKEN",
        "--role-token-env",
        help="Environment variable holding the campaign role token.",
    ),
    declared_role: str = typer.Option(
        "", "--declared-role", help="Optional declared campaign role verified against token."
    ),
    step_id: str = typer.Option("", "--step-id", help="Campaign step identifier for enqueue or direct."),
    reserved_gpu_hours: float = typer.Option(
        0.0, "--reserved-gpu-hours", help="Reserved GPU-hour budget envelope in campaign mode."
    ),
    cpu_validation_receipt: str = typer.Option(
        "", "--cpu-validation-receipt", help="CPU validation receipt required to enqueue a step."
    ),
    credential_refs: str = typer.Option(
        "", "--credential-refs", help="JSON mapping of `{credential:key}` placeholders to executor env names."
    ),
    telemetry_interval_s: float = typer.Option(
        2.0, "--telemetry-interval", help="Advisory per-UUID GPU telemetry poll cadence in seconds."
    ),
    descendant_settle_timeout: float = typer.Option(
        10.0, "--descendant-settle-timeout", hidden=True
    ),
    metrics_file: str = typer.Option(
        "", "--metrics-file", hidden=True, help="Optional JSON file of scalar metrics."
    ),
    per_query_file: str = typer.Option(
        "", "--per-query-file", hidden=True, help="Optional CSV/TSV/JSONL/JSON per-query file."
    ),
    harness_meta: str = typer.Option(
        "", "--harness-meta", hidden=True, help="JSON file of non-secret harness revision metadata."
    ),
    usage_jsonl: str = typer.Option(
        "", "--usage-jsonl", hidden=True, help="Completed external coding-agent JSON or JSONL file."
    ),
    slice_key: str = typer.Option(
        "family", "--slice-key", hidden=True, help="Cohort column name for --per-query-file."
    ),
    argv: list[str] = typer.Argument(None, help="Exact command and arguments after --."),
) -> None:
    """Run an existing command without Task YAML, LLM or UI, preserving its exit code.

    Without `--campaign-dir`, runs in standalone `external_observed` trust scope. With
    `--campaign-dir`, enforces campaign RBAC role tokens, atomic GPU-hour budget reservations,
    bounded profiles, and release-driven next-step dispatch (`direct`, `enqueue`, `dispatch`,
    `reconcile`, `snapshot`).
    """
    import os

    argv_list = list(argv or [])
    mode = campaign_mode.strip().lower()
    if (not campaign_dir or mode in ("direct", "enqueue")) and (
        not argv_list or not argv_list[0].strip()
    ):
        raise CliRefusal("provide a non-empty executable after --")
    _seconds(telemetry_interval_s, "--telemetry-interval", allow_zero=True)
    _seconds(descendant_settle_timeout, "--descendant-settle-timeout", allow_zero=True)
    inputs = _read_json_object(launch_inputs, "--launch-inputs") if launch_inputs else {}
    launch_fields = {"config_files", "data_slice", "hypothesis", "source_roots", "evaluator_files",
                     "resolved_config", "env_allowlist", "gpu_groups", "rendezvous_ports",
                     "rendezvous_host", "legacy_mask", "external_score", "evaluation_contract"}
    if not isinstance(inputs, dict) or set(inputs) - launch_fields:
        raise CliRefusal(f"launch inputs must contain only {sorted(launch_fields)}")
    cred_map = (_read_json_object(credential_refs, "--credential-refs", file=False)
                if credential_refs else None)
    telemetry_inputs = {}
    if harness_meta:
        telemetry_inputs["harness_meta"] = harness_meta
    if usage_jsonl:
        telemetry_inputs["usage_jsonl"] = usage_jsonl

    if not campaign_dir:
        from looplab.harness.gpu_telemetry import nvidia_smi_gpu_sampler

        result = wrap_command(
            name=name,
            argv=argv_list,
            run_root=run_root,
            gpus=gpus,
            profile=profile,
            idempotency_key=idempotency_key,
            admission_registry=Path(admission_registry) if admission_registry else None,
            stage=stage,
            gpu_sampler=nvidia_smi_gpu_sampler,
            telemetry_interval_s=telemetry_interval_s,
            descendant_settle_timeout=descendant_settle_timeout,
            metrics_file=metrics_file or None,
            per_query_file=per_query_file or None,
            slice_key=slice_key,
            **telemetry_inputs,
            **inputs,
        )
        result.setdefault("trust_scope", "standalone_wrap")
        typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True))
        code = result.get("exit_code") if result.get("status") != "outcome_unknown" else None
        raise typer.Exit(code if type(code) is int and code >= 0 else 1)

    from looplab.harness.campaign_rbac import CampaignNextStepQueue

    cdir = Path(campaign_dir)
    queue = CampaignNextStepQueue(cdir)
    token = os.environ.get(role_token_env, "")
    role_hdr = declared_role or None
    effective_run_root = Path(run_root) if run_root != "runs" else (cdir / "runs")
    if telemetry_inputs and mode not in ("direct", "dispatch"):
        raise CliRefusal("wrap telemetry files apply to direct or dispatch launches")

    if mode == "snapshot":
        snap = queue.snapshot(token=token, declared_role_header=role_hdr)
        typer.echo(json.dumps(snap, ensure_ascii=False, sort_keys=True))
        raise typer.Exit(0)
    if mode == "reconcile":
        rec = queue.reconcile_settlements(
            token=token, run_root=effective_run_root, declared_role_header=role_hdr
        )
        typer.echo(json.dumps({"reconciled": rec}, ensure_ascii=False, sort_keys=True))
        raise typer.Exit(0)
    if mode == "enqueue":
        enq = queue.enqueue_prepared_step(
            token=token,
            step_id=step_id,
            name=name,
            argv=argv_list,
            gpus=gpus,
            reserved_gpu_hours=reserved_gpu_hours,
            profile=profile,
            cpu_validation_receipt=cpu_validation_receipt,
            credential_refs=cred_map,
            declared_role_header=role_hdr,
            stage=stage,
            launch_inputs=inputs or None,
        )
        typer.echo(json.dumps(enq, ensure_ascii=False, sort_keys=True))
        raise typer.Exit(0)
    if mode == "dispatch":
        from looplab.harness.gpu_telemetry import nvidia_smi_gpu_sampler

        disp = queue.dispatch_next_on_release(
            token=token,
            run_root=effective_run_root,
            declared_role_header=role_hdr,
            admission_registry=Path(admission_registry) if admission_registry else None,
            stage=stage,
            gpu_sampler=nvidia_smi_gpu_sampler,
            telemetry_interval_s=telemetry_interval_s,
            **telemetry_inputs,
            **inputs,
        )
        typer.echo(json.dumps({"dispatched": disp}, ensure_ascii=False, sort_keys=True))
        if disp is None:
            raise typer.Exit(0)
        rc = (disp.get("receipt") or {}).get("exit_code")
        raise typer.Exit(rc if type(rc) is int and rc >= 0 else 1)
    if mode != "direct":
        raise CliRefusal(f"unknown --campaign-mode {campaign_mode!r}")

    from looplab.harness.gpu_telemetry import nvidia_smi_gpu_sampler

    result = queue.launch_gpu_direct(
        token=token,
        declared_role_header=role_hdr,
        step_id=step_id or None,
        reserved_gpu_hours=reserved_gpu_hours if reserved_gpu_hours > 0 else None,
        credential_refs=cred_map,
        name=name,
        argv=argv_list,
        run_root=effective_run_root,
        gpus=gpus,
        profile=profile,
        idempotency_key=idempotency_key,
        admission_registry=Path(admission_registry) if admission_registry else None,
        stage=stage,
        gpu_sampler=nvidia_smi_gpu_sampler,
        telemetry_interval_s=telemetry_interval_s,
        **telemetry_inputs,
        **inputs,
    )
    result["trust_scope"] = "campaign_rbac"
    typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True))
    code = result.get("exit_code") if result.get("status") != "outcome_unknown" else None
    raise typer.Exit(code if type(code) is int and code >= 0 else 1)


@app.command()
def ingest(
    manifest: str = typer.Argument(..., help="Version 1 external attempt manifest."),
    run_dir: str = typer.Argument(..., help="Existing offline run directory."),
    apply: bool = typer.Option(False, "--apply", help="Register the verified receipt."),
) -> None:
    """Validate a completed external attempt and optionally register its evidence."""

    from looplab.harness.attempt_import import ingest_attempt

    row = ingest_attempt(Path(manifest), Path(run_dir), apply=apply)
    typer.echo(json.dumps(row, ensure_ascii=False, sort_keys=True))


@app.command()
def status(
    source: str = typer.Argument("", help="Native run directory or attempt receipt."),
    run_root: str = typer.Option("", "--run-root"),
    name: str = typer.Option("", "--name"),
    idempotency_key: str = typer.Option("", "--idempotency-key"),
):
    """Read a compact attempt status."""

    from looplab.harness.status_projection import compare_attempts, discover_attempts, encode_status

    if source and (run_root or name or idempotency_key):
        raise CliRefusal("use either SOURCE or --run-root lookup options, not both")
    if not source and not (run_root and (name or idempotency_key)):
        raise CliRefusal("provide SOURCE or --run-root with --name / --idempotency-key")
    paths = ([Path(source)] if source else
             discover_attempts(Path(run_root), name=name, idempotency_key=idempotency_key))
    typer.echo(encode_status(compare_attempts(paths)).decode())


@app.command("attempt-abort")
def abort_external_attempt(
    receipt: str,
    attempt_id: str = typer.Option(..., "--attempt-id"),
    expected_incarnation: str = typer.Option(..., "--expected-incarnation"),
):
    """Request abort of the exact running external attempt."""

    from looplab.harness.external_attempts import attempt_abort

    typer.echo(json.dumps(attempt_abort(Path(receipt), attempt_id=attempt_id,
                                        expected_incarnation=expected_incarnation)))


@app.command()
def compare(sources: list[str] = typer.Argument(..., help="Run directories or attempt receipts.")):
    """Compare compact status for native, wrapped or imported attempts."""

    from looplab.harness.status_projection import compare_attempts, encode_status

    typer.echo(encode_status(compare_attempts([Path(source) for source in sources])).decode())


@app.command("invalidate-evidence")
def invalidate_evidence(run_dir: str, subject: str, reason: str):
    """Withdraw a recorded evidence identity while the run is offline."""

    from looplab.events.eventstore import EventStore
    from looplab.events.invalidation import revoke_evidence
    from looplab.harness.external_attempts import ExternalAttemptRefusal
    from looplab.engine.run_lifecycle import offline_run

    rd = Path(run_dir).resolve(strict=True)
    with offline_run(rd, hold=True) as refusal:
        if refusal:
            raise ExternalAttemptRefusal("run_not_offline", refusal)
        store = EventStore(rd / "events.jsonl")
        store.read_all()
        result = revoke_evidence(store, subject, reason)
    typer.echo(json.dumps({"seq": result.seq, "subject": subject, "status": "INVALIDATED"}))


@app.command("run-stage-dag")
def run_stage_dag_command(manifest: str, workspace: str, journal: str,
                          parallel: int = typer.Option(4, "--parallel", min=1, max=32, help="Maximum concurrent stages.")):
    """Run or resume an operator-authored fork/join stage manifest."""

    from looplab.harness.stage_dag import run_stage_dag

    declaration = _read_json_object(manifest, "MANIFEST")
    try:
        row = run_stage_dag(declaration, Path(workspace), Path(journal), parallel=parallel)
    except (OSError, ValueError) as exc:
        raise CliRefusal(f"could not run stage DAG: {exc}") from exc
    typer.echo(json.dumps(row, sort_keys=True))
    if any(stage["status"] != "succeeded" for stage in row.values()):
        raise typer.Exit(1)


@app.command("config-ssot")
def config_ssot(
    run_root: str = typer.Argument("runs", help="Run root or single run directory."),
    architecture: str = typer.Option("", "--architecture", help="Filter by architecture or backbone."),
    dataset: str = typer.Option("", "--dataset", help="Filter by dataset name."),
    feature: str = typer.Option("", "--feature", help="Filter by declared feature tag."),
    protocol_digest: str = typer.Option("", "--protocol-digest",
                                        help="Require comparability with this 64-hex protocol digest."),
) -> None:
    """Query the unified native + imported Experiment Config & Lineage SSOT Index."""

    from looplab.harness.config_ssot import query_config_ssot

    root = Path(run_root)
    if not root.is_dir():
        raise CliRefusal(f"no such runs root: {root}")
    result = query_config_ssot(
        root,
        architecture=architecture or None,
        dataset=dataset or None,
        feature=feature or None,
        protocol_digest=protocol_digest or None,
    )
    typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True))


@app.command()
def wait(
    source: str = typer.Argument(..., help="Run directory or external attempt receipt to wait on."),
    node: int | None = typer.Option(None, "--node", help="Wait for one experiment id to settle."),
    until: str = typer.Option(
        "settled", "--until", help="Completion condition: settled, evaluated, or finished."
    ),
    timeout: float = typer.Option(600.0, "--timeout", help="Maximum wait time in seconds."),
    poll_interval: float = typer.Option(0.25, "--poll-interval", help="Check interval in seconds."),
) -> None:
    """Block until a run, experiment or external attempt settles and print a compact JSON receipt."""
    from looplab.harness.external_attempts import wait_for_target

    _seconds(timeout, "--timeout", allow_zero=True)
    _seconds(poll_interval, "--poll-interval")
    summary = wait_for_target(
        source,
        node_id=node,
        until=until,
        timeout_s=timeout,
        poll_interval_s=poll_interval,
    )
    typer.echo(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    if summary.get("timed_out"):
        raise typer.Exit(1)
