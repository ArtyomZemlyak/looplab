"""The FreeHand guide and opt-in onboarding files."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import TextIO

from looplab.protocol.dto import AgentGuidanceDial

GUIDE = """# LoopLab FreeHand guide

Use ordinary Bash to inspect files, debug a script, or run a quick probe. Keep
useful unmanaged evidence with `ll adopt <dir> --study-id <id>`. Put numeric
metrics in `metrics.json` and artifacts under `artifacts/`. Adopt a live PID
with 'll adopt PID --run-dir DIR --study-id ID'. Repeat to refresh PROGRESS.json.
These metrics remain self-reported. Use 'll run --no-wait' for managed jobs.
Use 'll backup --to DIR' and 'll restore DIR --to NEW_LOCAL_DIR' for journals.
With the listener stopped, inspect 'll recover-local --list' before '--all'.

Open a study with `ll start`, register a control, and keep related arms on
the same evaluation contract. Queue an experiment with
`ll submit --study-id <id> --cmd "bash train.sh"` or use `--stages-file` for a
Stage DAG. Use `ll wrap --study-id <id> -- bash train.sh` to capture a shell
command's logs and outputs under `$LOOPLAB_OUT_DIR` and attach the observation.
Use the same `LOOPLAB_STATE_DIR` for the CLI and the local control plane.

Declare inputs, outputs, and prerequisites for prep, train, eval, and post.
Use `ll stage begin`, `ll stage checkpoint`, and `ll stage done` inside managed
scripts. Execute a local DAG with `ll run --detached`. Repeat a local stage with
`--detached --resume-from eval --resume-of <attempt_id>` to reuse verified prerequisites.
Use `ll run --isolated` with a configured physical boundary when required.
Bind protected scorers to the authority's evaluation contract. Stable Parquet
row IDs let the scorer compare predictions against paired controls.

Read `ll status` for budgets, active slots, comparisons, and Kill-List context.
Use `ll wait <target>` for settlement. Claim work with `ll next` when you can
act, then acknowledge its frozen envelope with evidence. Request completion
with `ll finish` and verify the study reaches COMPLETED before reporting it.

Choose `--guidance freehand` for shell-first work, `advisory` for prompts
around preflight, or `strict` for an obligation checklist. Study policies control
enforcement for every guidance setting.
"""

_ADVICE = {
    AgentGuidanceDial.FREEHAND: "",
    AgentGuidanceDial.ADVISORY: (
        "\nBefore submitting, use `ll next --study-id <id>` to check for preflight work. "
        "Read the study's active problems and scope guards when choosing the next arm.\n"
    ),
    AgentGuidanceDial.STRICT: (
        "\nFor each obligation, read its scoped inputs and output schema. Run the required "
        "syntax, leakage, and activation checks, attach evidence, then acknowledge the claim. "
        "Use `ll wait <target>` to confirm blocking checks settled before proceeding.\n"
    ),
}


def skill_markdown(guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND) -> str:
    return (
        "---\nname: looplab-freehand\n"
        "description: Run and assess experiments with the LoopLab command protocol.\n---\n\n"
        + agents_markdown(guidance)
    )


def agents_markdown(guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND) -> str:
    return GUIDE + _ADVICE[guidance]


def hook_settings(*, command: str = "python -m looplab.clients.cli guide",
                  guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND) -> dict:
    """Generate handler settings for agents supporting JSON command hooks."""
    if guidance != AgentGuidanceDial.FREEHAND:
        command += " --guidance " + guidance
    return {"hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": command + " --hook PreToolUse"}]}],
        "Stop": [{"hooks": [{"type": "command", "command": command + " --hook Stop"}]}],
    }}


def render(format_name: str, guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND) -> str:
    if format_name == "skill":
        return skill_markdown(guidance)
    if format_name == "hooks":
        return json.dumps(hook_settings(guidance=guidance), indent=2) + "\n"
    return agents_markdown(guidance)


def write(path: Path, content: str) -> None:
    """Create an onboarding file or confirm that it already holds the same content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(content)
    except FileExistsError:
        if path.read_text(encoding="utf-8") != content:
            raise


def generate(destination: Path, *, guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND) -> tuple[Path, ...]:
    """Create missing files in a destination without replacing its existing instructions."""
    paths = {
        destination / "SKILL.md": render("skill", guidance),
        destination / "AGENTS.md": render("agents-md", guidance),
        destination / "hooks.json": render("hooks", guidance),
    }
    for path, content in paths.items():
        write(path, content)
    return tuple(paths)


def run_hook(event: str, stdin: TextIO | None = None, stdout: TextIO | None = None, *,
             guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND) -> None:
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
            + _ADVICE[guidance]
        )}}
    else:
        output = {
            "systemMessage": "Use ll wait for outstanding targets and confirm COMPLETED "
                             "before reporting a finished study.",
        }
    print(json.dumps(output), file=target)


def _frontmatter(content: str) -> dict:
    """A deliberately small metadata grammar. No constructors or interpolation."""
    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    try:
        end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
    except StopIteration:
        raise ValueError("Unterminated skill frontmatter") from None
    values = {}
    current = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.lstrip().startswith("- ") and current == "roles":
            values["roles"].append(line.lstrip()[2:].strip().strip("'\""))
            continue
        key, sep, raw = line.partition(":")
        key, raw = key.strip(), raw.strip()
        current = None
        if not sep or key not in {"name", "description", "roles", "role"}:
            continue
        if key in values:
            raise ValueError("Duplicate skill metadata field")
        if key in {"roles", "role"}:
            current = "roles"
            if "roles" in values:
                raise ValueError("Duplicate skill role definition")
            values["roles"] = [
                part.strip().strip("'\"") for part in raw.strip("[]").split(",") if part.strip()
            ]
        else:
            values[key] = raw.strip("'\"")
    return values


def discover_skills(workspace: Path, *, role: str | None = None,
                    guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND) -> dict[str, dict]:
    from hashlib import sha256
    from looplab.runtime.workspace import project_skill_files

    builtin = skill_markdown(guidance).encode("utf-8")
    skills = {}

    def add(identifier: str, path: str, raw: bytes) -> None:
        content = raw.decode("utf-8")
        metadata = _frontmatter(content)
        roles = tuple(dict.fromkeys(metadata.get("roles", ())))
        if role and roles and role not in roles and "*" not in roles:
            return
        if identifier in skills:
            raise ValueError("Duplicate skill identifier")
        skills[identifier] = {
            "id": identifier,
            "name": metadata.get("name") or identifier,
            "description": metadata.get("description", ""),
            "roles": roles,
            "path": path,
            "sha256": sha256(raw).hexdigest(),
            "content": content,
        }

    add("looplab-freehand", "builtin/looplab-freehand/SKILL.md", builtin)
    for name, data in project_skill_files(Path(workspace)).items():
        parts = Path(name).parts
        if len(parts) == 4 and parts[-1] == "SKILL.md":
            add("project/" + parts[2], name, data)
    return skills


def skill_index(workspace: Path, *, role: str | None = None,
                guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND) -> list[dict]:
    return [
        {key: value for key, value in row.items() if key != "content"}
        for row in discover_skills(workspace, role=role, guidance=guidance).values()
    ]
