"""Zero-rewrite execution of an existing command as an external attempt."""
from __future__ import annotations

import json

import typer

from looplab.cli import app
from looplab.harness.external_attempts import wrap_command


@app.command(context_settings={"allow_interspersed_args": False})
def wrap(
    name: str = typer.Option(..., "--name", help="Safe external-attempt slug."),
    gpus: str = typer.Option("auto:0", "--gpus", help="auto:N, all, or ordinal/UUID selectors."),
    profile: str = typer.Option("default", "--profile",
                                help="default, agent-minimal, cpu, gpu-smoke, or a JSON profile."),
    idempotency_key: str = typer.Option("", "--idempotency-key",
                                        help="Retry this exact invocation without spawning twice."),
    run_root: str = typer.Option("runs", "--run-root", help="Directory for external receipts."),
    launch_inputs: str = typer.Option("", "--launch-inputs", help="JSON file of config_files and data_slice."),
    admission_registry: str = typer.Option("", "--admission-registry",
                                           help="JSON Bug Registry and Kill-List checked before lease."),
    stage: str = typer.Option("fit", "--stage", help="Target stage role for pre-lease bug checks."),
    argv: list[str] = typer.Argument(..., help="Exact command and arguments after --."),
) -> None:
    """Run an existing command without Task YAML, LLM or UI, preserving its exit code.

    The durable receipt records redacted argv/cwd, the process and device lease, external_observed
    trust and redacted output. Repeating the same key returns the original outcome; a different
    body under that key conflicts. `auto:0` is the default, so GPU access is opt-in.
    """
    from pathlib import Path

    inputs = json.loads(Path(launch_inputs).read_text(encoding="utf-8")) if launch_inputs else {}
    if not isinstance(inputs, dict) or set(inputs) - {"config_files", "data_slice", "hypothesis"}:
        raise typer.BadParameter(
            "launch inputs must contain only config_files, data_slice and hypothesis")
    result = wrap_command(name=name, argv=argv, run_root=run_root, gpus=gpus,
                          profile=profile, idempotency_key=idempotency_key,
                          admission_registry=Path(admission_registry) if admission_registry else None,
                          stage=stage, **inputs)
    typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True))
    code = result.get("exit_code")
    raise typer.Exit(code if type(code) is int and code >= 0 else 1)


@app.command()
def ingest(
    manifest: str = typer.Argument(..., help="Version 1 external attempt manifest."),
    run_dir: str = typer.Argument(..., help="Existing offline run directory."),
    apply: bool = typer.Option(False, "--apply", help="Register the verified receipt."),
) -> None:
    """Validate a completed external attempt and optionally register its evidence."""
    from pathlib import Path

    from looplab.harness.attempt_import import ingest_attempt

    row = ingest_attempt(Path(manifest), Path(run_dir), apply=apply)
    typer.echo(json.dumps(row, ensure_ascii=False, sort_keys=True))


@app.command()
def status(source: str = typer.Argument(..., help="Native run directory or attempt receipt.")):
    """Read a compact attempt status."""
    from pathlib import Path

    from looplab.harness.status_projection import compare_attempts, encode_status

    typer.echo(encode_status(compare_attempts([Path(source)])).decode())


@app.command()
def compare(sources: list[str] = typer.Argument(..., help="Run directories or attempt receipts.")):
    """Compare compact status for native, wrapped or imported attempts."""
    from pathlib import Path

    from looplab.harness.status_projection import compare_attempts, encode_status

    typer.echo(encode_status(compare_attempts([Path(source) for source in sources])).decode())


@app.command("invalidate-evidence")
def invalidate_evidence(run_dir: str, subject: str, reason: str):
    """Withdraw a recorded evidence identity while the run is offline."""
    from pathlib import Path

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
                          parallel: int = typer.Option(4, "--parallel")):
    """Run or resume an operator-authored fork/join stage manifest."""
    from pathlib import Path

    from looplab.harness.stage_dag import run_stage_dag

    row = run_stage_dag(json.loads(Path(manifest).read_text(encoding="utf-8")),
                        Path(workspace), Path(journal), parallel=parallel)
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
    from pathlib import Path

    from looplab.harness.config_ssot import query_config_ssot

    result = query_config_ssot(
        Path(run_root),
        architecture=architecture or None,
        dataset=dataset or None,
        feature=feature or None,
        protocol_digest=protocol_digest or None,
    )
    typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True))
