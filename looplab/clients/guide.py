"""The FreeHand guide and opt-in onboarding files."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import TextIO

from looplab.protocol.dto import AgentGuidanceDial

GUIDE = """# LoopLab FreeHand guide (Scenario -> Command)

Share `LOOPLAB_STATE_DIR` (or `LOOPLAB_URL` + token) between CLI and daemon; check
`ll guide --json` for live connection status.

- **Quick probe:** Use ordinary Bash for debugging; wrap shell runs via
  `ll wrap --study-id ID -- bash train.sh` or import past/live work read-only with
  `ll adopt <dir|PID> --study-id ID` (`metrics.json`, `PROGRESS.json`, `artifacts/`).
- **Start study:** `ll start --request @study.json` (pass `create_spec`, `domain`,
  and an exploratory `eval_contracts` entry; see `ll guide --json` for full JSON).
- **Managed run (CPU/GPU):** `ll run --study-id s1 --gpus 2 --from parent --vs ctrl --cmd 'python train.py'`
  (write JSON metrics to `$LOOPLAB_METRICS_PATH` or `$LOOPLAB_OUT_DIR/metrics.json`;
  add `--no-wait` to background, `--gpu-indices 2,3` to pin, or
  `ll submit --study-id s1 --cmd ...` / `--stages-file`).
- **Local DAG / resume:** `ll run --detached --study-id s1 --resume-from eval --resume-of <attempt_id>`
  (`ll stage begin`, `ll stage checkpoint`, `ll stage done`; `--isolated` with a boundary).
- **Monitor & lineage:** `ll status s1 --telemetry`, `ll wait <target>`,
  `ll lineage --study s1` (supports unique 8-char ID prefixes).
- **Cancel / queue edit:** `ll cancel <attempt_id> --study s1` frees leased GPUs;
  `ll amend --study s1 --plan '{"attempts":{"next":{"action":"park"}}}' --preview`
  (`park`, `resume`, `reprioritize`, `supersede`, `cancel`).
- **Record decision & close:**
  `ll verdict <attempt_id> --study s1 --decision GO --impl CLEAN --summary "..."`
  (`GO|PIVOT|KILL|INCONCLUSIVE`), `ll next` for obligations, `ll finish` to confirm
  `COMPLETED`, `ll backup`/`ll restore`/`ll recover-local --list` for durability.
- **Domain packs & dial:** Inspect `ll guide --json` for installed domain pack
  orchestrators and live daemon status. Pick `--guidance` (`freehand`, `advisory`,
  or `strict`). Project skills are declarative guidance only.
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
    lines = content.removeprefix("\ufeff").splitlines()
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
        content = raw.decode("utf-8-sig")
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


def pack_guides() -> list[dict[str, str]]:
    """Discover installed domain pack agent playbooks without hardcoding them in core."""
    from importlib import import_module
    from importlib.metadata import entry_points
    import pkgutil

    import looplab.packs as packs_pkg

    found: list[dict[str, str]] = []
    seen: set[str] = set()
    candidates: list[tuple[str, str]] = []
    for ep in entry_points(group="looplab.packs"):
        module_name = ep.value.partition(":")[0]
        candidates.append((ep.name, module_name))
    for info in pkgutil.iter_modules(packs_pkg.__path__):
        if info.ispkg:
            candidates.append((info.name.replace("_", "-"), f"{packs_pkg.__name__}.{info.name}"))
    for name, module_name in candidates:
        if module_name in seen:
            continue
        seen.add(module_name)
        try:
            mod = import_module(module_name)
        except ImportError:
            continue
        text = getattr(mod, "AGENT_GUIDE", None)
        if isinstance(text, str) and text.strip():
            found.append({
                "pack": name,
                "module": module_name,
                "version": str(getattr(mod, "PACK_VERSION", "")),
                "guide": text.strip(),
            })
    return found


def guide_payload(
    *,
    state_dir: Path,
    endpoint: str,
    transport: str,
    reachable: bool,
    guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND,
) -> dict:
    """Structured machine-readable onboarding and live connection diagnostics for `ll guide --json`."""
    return {
        "guidance": guidance.value,
        "connection": {
            "state_dir": str(state_dir),
            "endpoint": endpoint,
            "transport": transport,
            "reachable": reachable,
        },
        "scenarios": [
            {"scenario": "inspect_status", "command": "ll status [STUDY_ID] [--telemetry]"},
            {
                "scenario": "start_study",
                "command": (
                    "ll start --request '{\"create_spec\":{\"study_id\":\"ID\",\"task_key\":\"ml\"},"
                    "\"domain\":\"ml\",\"protocol\":{\"eval_contracts\":[{\"eval_contract_id\":\"open\","
                    "\"closure_sha256\":\"open\",\"release_id\":\"dev\",\"endpoint\":\"score\"}]}}'"
                ),
            },
            {
                "scenario": "managed_run",
                "command": (
                    "ll run --study-id ID [--gpus N] [--gpu-indices I,J] [--from PARENT] [--vs CTRL] --cmd '...'"
                ),
            },
            {"scenario": "wrap_shell", "command": "ll wrap --study-id ID -- bash train.sh"},
            {"scenario": "adopt_existing", "command": "ll adopt <DIR|PID> [--run-dir DIR] --study-id ID"},
            {"scenario": "view_lineage", "command": "ll lineage --study ID [--json]"},
            {
                "scenario": "record_verdict",
                "command": (
                    "ll verdict <ATTEMPT_ID> --study ID --decision GO|PIVOT|KILL|INCONCLUSIVE "
                    "--impl CLEAN --summary '...'"
                ),
            },
            {"scenario": "cancel_active", "command": "ll cancel <ATTEMPT_ID|INVOCATION_KEY> [--study ID]"},
            {
                "scenario": "amend_queue",
                "command": "ll amend --study ID --plan '{\"attempts\":{...}}' [--preview] [--reason '...']",
            },
            {"scenario": "durable_backup", "command": "ll backup --state-dir DIR --to BACKUP_DIR"},
        ],
        "packs": pack_guides(),
    }
