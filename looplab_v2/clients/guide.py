"""The FreeHand guide and opt-in onboarding files."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import TextIO

GUIDE = """# LoopLab FreeHand guide

Use ordinary bash for a quick debug probe, inspecting files, or testing a command.
If you want to keep evidence from unmanaged work, use `ll adopt <dir>`. Adopted
metrics retain their self-reported provenance.

Open one explicit study with `ll start` and keep related arms in it. Register a
control and use the same evaluation contract for each comparison. For a real
experiment, use `ll wrap -- bash train.sh` or `ll submit --stages stages.yaml`.
Managed stages unlock device leasing, immutable evidence, content-addressed
caching, resumable attempts, scope-aware Kill-List checks, and paired comparisons.
Use the isolated mode when the protocol requires protected scoring.

Put plain argument vectors in steps such as prep, train, eval, and post. Declare
each step's prerequisites, inputs, and outputs. Keep the scorer bound to its
evaluation contract. Use `ll stage begin`, `ll stage checkpoint`, and
`ll stage done` inside managed scripts. Write per-query predictions as Parquet
with stable row identities for paired analysis. Reuse earlier work only when
the runtime can verify the producer and its artifacts.

Read `ll status` for the compact science, resource, and obligation meter. Use
`ll wait <target>` to receive settlement instead of polling with sleeps. Use
`ll next` to see available work and claim it only when you're ready to act.
Acknowledge obligations with their frozen envelope and evidence.

Use `ll finish` to request completion with evidence references. Wait for
COMPLETED before presenting the study as finished. Publish only after a human
has reviewed the exact destination and approved the draft.
"""


def skill_markdown() -> str:
    return (
        "---\nname: looplab-freehand\n"
        "description: Run and assess experiments with the LoopLab command protocol.\n---\n\n"
        + GUIDE
    )


def agents_markdown() -> str:
    return GUIDE


def hook_settings(*, command: str = "python -m looplab_v2.clients.cli guide") -> dict:
    """Generate handler settings for agents supporting JSON command hooks."""
    return {"hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": command + " --hook PreToolUse"}]}],
        "Stop": [{"hooks": [{"type": "command", "command": command + " --hook Stop"}]}],
    }}


def generate(destination: Path) -> tuple[Path, ...]:
    """Create missing files in a destination without replacing its existing instructions."""
    paths = {
        destination / "SKILL.md": skill_markdown(),
        destination / "AGENTS.md": agents_markdown(),
        destination / "hooks.json": json.dumps(hook_settings(), indent=2) + "\n",
    }
    destination.mkdir(parents=True, exist_ok=True)
    for path, content in paths.items():
        try:
            with path.open("x", encoding="utf-8") as file:
                file.write(content)
        except FileExistsError:
            if path.read_text(encoding="utf-8") != content:
                raise
    return tuple(paths)


def run_hook(event: str, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
    source, target = stdin or sys.stdin, stdout or sys.stdout
    try:
        payload = json.load(source)
    except ValueError:
        return
    if not isinstance(payload, dict) or payload.get("hook_event_name", event) != event:
        return
    if event == "PreToolUse":
        output = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": (
            "Plain bash is fine for probes. For study evidence, submit a staged attempt or use ll wrap."
        )}}
    else:
        output = {"systemMessage": "Use ll wait for outstanding targets and confirm COMPLETED before reporting a finished study."}
    print(json.dumps(output), file=target)
