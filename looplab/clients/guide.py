"""The FreeHand guide, progressive skill router, and opt-in onboarding files."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import TextIO

from looplab.protocol.dto import AgentGuidanceDial

GUIDE = """# LoopLab FreeHand guide (Scenario -> Command)

Share `LOOPLAB_STATE_DIR` (or `LOOPLAB_URL` + token) between CLI and daemon; check
`ll guide --json` for live reachability, `skills_index`, `api_map`, and packs.

- **Start study:** `ll start --request @study.json` (pass `create_spec`, `domain`,
  and an exploratory `eval_contracts` entry; see `ll guide --skill quickstart-and-adopt`).
- **Managed run:** `ll run --study-id s1 --topology 1+3 --from parent --vs ctrl --cmd 'python train.py'`
  (`--gpus N`, `--vendor nvidia|amd|tpu|cpu`, `--cpus C`, `--ram-mib M`, `--gpu-indices I,J`,
  `--resume-from <ckpt>`, `--no-wait`, or `ll submit --stages-file stages.yaml`; write JSON metrics to
  `$LOOPLAB_METRICS_PATH` and emit markers via `ll stage checkpoint`).
- **Bash probe & adopt:** Plain Bash is fine for quick probes; supervise commands with
  `ll wrap --study-id s1 -- bash train.sh` or import existing/live runs read-only via
  `ll adopt <dir|PID> --study-id s1`.
- **Monitor & lineage:** `ll status s1 --telemetry`, `ll wait <target>`,
  `ll lineage --study s1` (unique `>=8`-char prefixes work across commands).
- **Queue steering & cancel:** `ll cancel <target> --study s1` frees resources;
  `ll amend --study s1 --plan '{"attempts":{"a1b2c3d4":{"action":"park"}}}' --preview`.
- **Verdict & close:** `ll verdict <id> --study s1 --decision GO|PIVOT|KILL|INCONCLUSIVE --impl CLEAN --summary "..."`
  (`PIVOT` + `DEFECTIVE_IMPL` on failed runs); `ll finish s1 --intent complete --summary "..."`.
- **Skills & API map:** List playbooks via `ll guide --skills`, load `ll guide --skill <topic>`,
  or read `docs/api/INDEX.md`.
"""

_ADVICE = {
    AgentGuidanceDial.FREEHAND: "",
    AgentGuidanceDial.ADVISORY: (
        "\nAdvisory guidance: before submitting, use `ll next --study-id <id>` to check for preflight work. "
        "Read the study's active problems and scope guards when choosing the next arm.\n"
    ),
    AgentGuidanceDial.STRICT: (
        "\nStrict guidance: for each obligation, read its scoped inputs and output schema. Run the required "
        "syntax, leakage, and activation checks, attach evidence, then acknowledge the claim. "
        "Use `ll wait <target>` to confirm blocking checks settled before proceeding.\n"
    ),
}

BUILTIN_SKILL_TOPICS = (
    "quickstart-and-adopt",
    "compute-topologies",
    "multi-arm-branching",
    "debugging-and-recovery",
    "evaluation-and-verdicts",
    "reporting-and-knowledge",
    "writing-domain-packs",
)

API_MAP = (
    "docs/api/INDEX.md",
    "docs/api/cli.md",
    "docs/api/python-sdk.md",
    "docs/api/http-and-mcp.md",
    "docs/api/ports-and-packs.md",
)


def skill_markdown(guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND) -> str:
    return (
        "---\nname: looplab-freehand\n"
        "description: Run and assess experiments with the LoopLab command protocol.\n---\n\n"
        + agents_markdown(guidance)
    )


def agents_markdown(guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND) -> str:
    return GUIDE + _ADVICE[guidance]


def hook_settings(
    *, command: str = "python -m looplab.clients.cli guide",
    guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND,
) -> dict[str, object]:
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


def run_hook(
    event: str, stdin: TextIO | None = None, stdout: TextIO | None = None, *,
    guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND,
) -> None:
    source, target = stdin or sys.stdin, stdout or sys.stdout
    try:
        payload = json.load(source)
    except ValueError:
        return
    if not isinstance(payload, dict) or payload.get("hook_event_name", event) != event:
        return
    if event == "PreToolUse":
        output: dict[str, object] = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": (
            "Plain bash is fine for probes. For study evidence, submit a staged attempt or use ll wrap."
            + _ADVICE[guidance]
        )}}
    else:
        output = {
            "systemMessage": "Use ll wait for outstanding targets and confirm COMPLETED "
                             "before reporting a finished study.",
        }
    print(json.dumps(output), file=target)


def _frontmatter(content: str) -> dict[str, object]:
    """A deliberately small metadata grammar. No constructors or interpolation."""
    lines = content.removeprefix("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    try:
        end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
    except StopIteration:
        raise ValueError("Unterminated skill frontmatter") from None
    values: dict[str, object] = {}
    current = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.lstrip().startswith("- ") and current == "roles":
            role_list = values["roles"]
            if isinstance(role_list, list):
                role_list.append(line.lstrip()[2:].strip().strip("'\""))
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


def _packaged_builtin_skills() -> list[tuple[str, str, bytes]]:
    skills_dir = Path(__file__).resolve().parents[1] / "skills"
    loaded: list[tuple[str, str, bytes]] = []
    for topic in BUILTIN_SKILL_TOPICS:
        skill_file = skills_dir / topic / "SKILL.md"
        if skill_file.is_file() and not skill_file.is_symlink():
            loaded.append((f"builtin/{topic}", f"builtin/{topic}/SKILL.md", skill_file.read_bytes()))
    return loaded


def _external_pack_skills() -> list[tuple[str, str, bytes]]:
    """Discover optional pack-provided skills via `entry_points(group='looplab.skills')`."""
    from importlib import import_module
    from importlib.metadata import entry_points

    loaded: list[tuple[str, str, bytes]] = []
    for ep in entry_points(group="looplab.skills"):
        mod_name, _, attr = ep.value.partition(":")
        try:
            mod = import_module(mod_name)
            provider = getattr(mod, attr) if attr else getattr(mod, "load_skills", None)
            items = provider() if callable(provider) else None
        except Exception:  # noqa: BLE001 — broken external plugin must not break core onboarding
            continue
        if isinstance(items, dict):
            for key, body in sorted(items.items()):
                raw = body.encode("utf-8") if isinstance(body, str) else body
                if isinstance(raw, bytes):
                    skill_id = f"pack/{ep.name}/{key}"
                    loaded.append((skill_id, f"{skill_id}/SKILL.md", raw))
    return loaded


def discover_skills(
    workspace: Path, *, role: str | None = None,
    guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND,
) -> dict[str, dict[str, object]]:
    from hashlib import sha256
    from looplab.runtime.workspace import project_skill_files

    builtin = skill_markdown(guidance).encode("utf-8")
    skills: dict[str, dict[str, object]] = {}

    def add(identifier: str, path: str, raw: bytes) -> None:
        content = raw.decode("utf-8-sig")
        metadata = _frontmatter(content)
        raw_roles = metadata.get("roles", ())
        roles = tuple(dict.fromkeys(raw_roles)) if isinstance(raw_roles, (list, tuple)) else ()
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
    for identifier, rel_path, raw in _packaged_builtin_skills():
        add(identifier, rel_path, raw)
    for identifier, rel_path, raw in _external_pack_skills():
        if identifier not in skills:
            add(identifier, rel_path, raw)
    for name, data in project_skill_files(Path(workspace)).items():
        parts = Path(name).parts
        if len(parts) == 4 and parts[-1] == "SKILL.md":
            add("project/" + parts[2], name, data)
    return skills


def skill_index(
    workspace: Path, *, role: str | None = None,
    guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND,
) -> list[dict[str, object]]:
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
    workspace: Path | None = None,
) -> dict[str, object]:
    """Structured machine-readable onboarding and live connection diagnostics for `ll guide --json`."""
    try:
        indexed_skills = skill_index(workspace or Path.cwd(), guidance=guidance)
    except Exception:  # noqa: BLE001 — fall back to builtin skills if cwd has unreadable project skills
        indexed_skills = [
            {k: v for k, v in row.items() if k != "content"}
            for row in discover_skills(state_dir, guidance=guidance).values()
            if not str(row["id"]).startswith("project/")
        ]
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
                    "ll run --study-id ID [--topology 1+3|2+2|cpu] [--gpus N] [--vendor nvidia|amd|tpu] "
                    "[--cpus C] [--ram-mib M] [--from PARENT] [--vs CTRL] --cmd '...'"
                ),
            },
            {"scenario": "wrap_shell", "command": "ll wrap --study-id ID -- bash train.sh"},
            {"scenario": "adopt_existing", "command": "ll adopt <DIR|PID> [--run-dir DIR] --study-id ID"},
            {"scenario": "view_lineage", "command": "ll lineage --study ID [--json]"},
            {
                "scenario": "record_verdict",
                "command": (
                    "ll verdict <ATTEMPT_ID> --study ID --decision GO|PIVOT|KILL|INCONCLUSIVE "
                    "--impl CLEAN|DEFECTIVE_IMPL --summary '...'"
                ),
            },
            {"scenario": "cancel_active", "command": "ll cancel <ATTEMPT_ID|INVOCATION_KEY> [--study ID]"},
            {
                "scenario": "amend_queue",
                "command": "ll amend --study ID --plan '{\"attempts\":{...}}' [--preview] [--reason '...']",
            },
            {"scenario": "finish_study", "command": "ll finish ID --intent complete --summary '...'"},
            {"scenario": "read_skill", "command": "ll guide --skill <TOPIC>"},
        ],
        "skills_index": indexed_skills,
        "api_map": list(API_MAP),
        "packs": pack_guides(),
    }
