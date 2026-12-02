"""Declarative Composite Gate Contract evaluation."""
from __future__ import annotations

import json
from pathlib import Path

import typer

from looplab.cli import app


@app.command("composite-gate")
def composite_gate(
    contract: str = typer.Argument(..., help="Versioned gate contract JSON."),
    evidence: str = typer.Argument(..., help="Cohort and condition evidence JSON."),
) -> None:
    """Evaluate a multi-metric, multi-cohort gate with paired CIs and honest Holm families.

    Prints PASS/FAIL/UNKNOWN and a deterministic verdict digest. The scalar champion is unchanged.
    A validator key, when required, is read from LOOPLAB_GATE_VALIDATOR_KEY_<VALIDATOR_ID>.
    """
    from looplab.harness.per_query import evaluate_composite_gate

    try:
        contract_body = json.loads(Path(contract).read_text(encoding="utf-8"))
        evidence_body = json.loads(Path(evidence).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        from looplab.cli import CliRefusal
        raise CliRefusal(f"cannot read composite gate input: {exc}") from exc
    result = evaluate_composite_gate(contract_body, evidence_body)
    typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True))
    verdict = result["gate_verdict"]
    raise typer.Exit(0 if verdict == "PASS" else 1 if verdict == "FAIL" else 2)
