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
    argv: list[str] = typer.Argument(..., help="Exact command and arguments after --."),
) -> None:
    """Run an existing command without Task YAML, LLM or UI, preserving its exit code.

    The durable receipt records exact argv/cwd, the process and device lease, external_observed
    trust and redacted output. Repeating the same key returns the original outcome; a different
    body under that key conflicts. `auto:0` is the default, so GPU access is opt-in.
    """
    result = wrap_command(name=name, argv=argv, run_root=run_root, gpus=gpus,
                          profile=profile, idempotency_key=idempotency_key)
    typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True))
    code = result.get("exit_code")
    raise typer.Exit(code if type(code) is int and code >= 0 else 1)
