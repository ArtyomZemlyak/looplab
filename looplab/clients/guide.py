"""The FreeHand guide, progressive skill router, and opt-in onboarding files."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from typing import TextIO

from looplab import __version__ as _LOOPLAB_VERSION
from looplab.protocol.dto import AgentGuidanceDial

GUIDE = """# LoopLab FreeHand guide (Scenario -> Command)

Share `LOOPLAB_STATE_DIR` (or `LOOPLAB_URL` + token) between CLI and daemon; check
`ll guide --json` for live reachability, `skills_index`, `api_map`, and packs.

- **Start study:** `ll start s1 --preset heavy-gpu-ddp --contract main_eval --device-hours-cap 64`
  (or `ll start --request @study.json`; see `ll guide --skill quickstart-and-adopt`).
- **Managed run:** `ll run --study-id s1 --topology 1+3 --from parent --vs ctrl --cmd 'python train.py'`
  (`--gpus N`, `--vendor nvidia|amd|tpu|cpu`, `--cpus C`, `--ram-mib M`, `--resume-from <ckpt>`, `--no-wait`,
  or `ll submit --recipe wave.yaml --preview`; write metrics to `$LOOPLAB_METRICS_PATH`).
- **Bash probe & adopt:** Supervise commands with `ll wrap --study-id s1 -- bash train.sh`,
  record markers with `ll stage checkpoint`, or import existing runs read-only via `ll adopt <dir|PID> --study-id s1`.
- **Monitor, logs & lineage:** `ll status s1 --telemetry`, `ll logs <attempt> [--stage <id>]`,
  `ll wait <target>`, `ll lineage --study s1` (unique prefixes and arm names work).
- **Queue, timeouts & cancel:** `ll cancel <target> --study s1`;
  `ll stage extend-timeout <attempt> --stage fit --timeout-s 36000`;
  `ll amend s1 --device-hours-cap 72` or `--plan '{"attempts":{"a1b2c3d4":{"action":"park"}}}' --preview`.
- **Verdict & close:** `ll verdict <id> --study s1 --decision GO|PIVOT|KILL|INCONCLUSIVE --impl CLEAN --summary "..."`
  (`PIVOT` + `DEFECTIVE_IMPL` on failed runs); `ll finish s1 --intent complete --summary "..."`.
- **Skills & API map:** `ll guide --skills`, `ll guide --skill <topic>`, or `docs/api/INDEX.md`.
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


_SAFE_SKILL_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z")


def _external_pack_skills() -> tuple[list[tuple[str, str, bytes]], list[dict[str, str]]]:
    """Discover optional pack-provided skills via `entry_points(group='looplab.skills')`."""
    from importlib import import_module
    from importlib.metadata import entry_points

    loaded: list[tuple[str, str, bytes]] = []
    diagnostics: list[dict[str, str]] = []
    for ep in entry_points(group="looplab.skills"):
        mod_name, _, attr = ep.value.partition(":")
        try:
            mod = import_module(mod_name)
            provider = getattr(mod, attr) if attr else getattr(mod, "load_skills", None)
            items = provider() if callable(provider) else None
        except Exception as exc:  # noqa: BLE001 — broken external plugin must not break core onboarding
            diagnostics.append({
                "id": f"pack/{ep.name}",
                "path": ep.value,
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue
        if not isinstance(ep.name, str) or not _SAFE_SKILL_SEGMENT.fullmatch(ep.name):
            diagnostics.append({
                "id": f"pack/{ep.name}",
                "path": ep.value,
                "error": "Invalid external skill pack identifier",
            })
            continue
        if isinstance(items, dict):
            for key, body in sorted(items.items()):
                if not isinstance(key, str) or not _SAFE_SKILL_SEGMENT.fullmatch(key) or ".." in key:
                    diagnostics.append({
                        "id": f"pack/{ep.name}/{key}",
                        "path": ep.value,
                        "error": "Invalid external skill topic key",
                    })
                    continue
                raw = body.encode("utf-8") if isinstance(body, str) else body
                if isinstance(raw, bytes):
                    skill_id = f"pack/{ep.name}/{key}"
                    loaded.append((skill_id, f"{skill_id}/SKILL.md", raw))
                else:
                    diagnostics.append({
                        "id": f"pack/{ep.name}/{key}",
                        "path": ep.value,
                        "error": "External skill content must be str or bytes",
                    })
    return loaded, diagnostics


def discover_skills_with_diagnostics(
    workspace: Path, *, role: str | None = None,
    guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND,
) -> tuple[dict[str, dict[str, object]], list[dict[str, str]]]:
    from hashlib import sha256
    from looplab.runtime.workspace import project_skill_files

    builtin = skill_markdown(guidance).encode("utf-8")
    skills: dict[str, dict[str, object]] = {}
    diagnostics: list[dict[str, str]] = []

    def add(identifier: str, path: str, raw: bytes, *, tolerate_errors: bool = False) -> None:
        try:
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
        except (UnicodeDecodeError, ValueError) as exc:
            if not tolerate_errors:
                raise
            diagnostics.append({"id": identifier, "path": path, "error": f"{type(exc).__name__}: {exc}"})

    add("looplab-freehand", "builtin/looplab-freehand/SKILL.md", builtin)
    for identifier, rel_path, raw in _packaged_builtin_skills():
        add(identifier, rel_path, raw)
    external_items, external_diags = _external_pack_skills()
    diagnostics.extend(external_diags)
    for identifier, rel_path, raw in external_items:
        add(identifier, rel_path, raw, tolerate_errors=True)
    for name, data in project_skill_files(Path(workspace)).items():
        parts = Path(name).parts
        if len(parts) == 4 and parts[-1] == "SKILL.md":
            add("project/" + parts[2], name, data, tolerate_errors=True)
    return skills, diagnostics


def discover_skills(
    workspace: Path, *, role: str | None = None,
    guidance: AgentGuidanceDial = AgentGuidanceDial.FREEHAND,
) -> dict[str, dict[str, object]]:
    skills, _ = discover_skills_with_diagnostics(workspace, role=role, guidance=guidance)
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
    candidates: list[tuple[str, str, bool]] = []
    for ep in entry_points(group="looplab.packs"):
        module_name = ep.value.partition(":")[0]
        candidates.append((ep.name, module_name, True))
    for info in pkgutil.iter_modules(packs_pkg.__path__):
        if info.ispkg:
            candidates.append((info.name.replace("_", "-"), f"{packs_pkg.__name__}.{info.name}", False))
    for name, module_name, is_external in candidates:
        if module_name in seen:
            continue
        seen.add(module_name)
        try:
            mod = import_module(module_name)
        except Exception as exc:  # noqa: BLE001 — broken external pack must never crash guide discovery
            if is_external:
                found.append({
                    "pack": name,
                    "module": module_name,
                    "version": "",
                    "guide": "",
                    "status": "failed_to_load",
                    "error": f"{type(exc).__name__}: {exc}",
                })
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
    skill_diagnostics: list[dict[str, str]] = []
    try:
        discovered, skill_diagnostics = discover_skills_with_diagnostics(workspace or Path.cwd(), guidance=guidance)
        indexed_skills = [
            {k: v for k, v in row.items() if k != "content"}
            for row in discovered.values()
        ]
    except Exception as exc:  # noqa: BLE001 — fall back to builtin+external skills if cwd has unreadable project skills
        skill_diagnostics.append({"id": "project/*", "path": str(workspace or Path.cwd()), "error": str(exc)})
        fallback, ext_diags = discover_skills_with_diagnostics(state_dir, guidance=guidance)
        skill_diagnostics.extend(ext_diags)
        indexed_skills = [
            {k: v for k, v in row.items() if k != "content"}
            for row in fallback.values()
            if not str(row["id"]).startswith("project/")
        ]
    payload: dict[str, object] = {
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
                    "ll run --study-id ID [--topology 1+3|2+2|cpu] [--gpus N] [--vendor nvidia|amd|rocm|tpu|cpu] "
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
    if skill_diagnostics:
        payload["skill_diagnostics"] = skill_diagnostics
    return payload


def render_compact(
    *,
    state_dir: Path,
    endpoint: str,
    reachable: bool,
    workspace: Path | None = None,
    active_studies: list[str] | tuple[str, ...] = (),
    version: str = _LOOPLAB_VERSION,
) -> str:
    """Return a concise (<= 1.5 KiB) agent onboarding card with live server and .looplab/ state."""
    from looplab.runtime.project_config import discover_project_config

    contracts: list[str] = []
    templates: list[str] = []
    gates: list[str] = []
    config_error = ""
    if workspace is not None:
        try:
            cfg = discover_project_config(workspace)
            contracts = [c.eval_contract_id for c in cfg.contracts]
            templates = sorted(cfg.templates)
            gates = sorted(cfg.gates)
        except Exception as exc:  # noqa: BLE001 — compact guide never crashes on bad local config
            config_error = str(exc)[:120]
    studies_str = ", ".join(active_studies[:5]) if active_studies else "none"
    contracts_str = ", ".join(contracts[:6]) if contracts else "none"
    templates_str = ", ".join(templates[:5]) if templates else "none"
    gates_str = ", ".join(gates[:5]) if gates else "none"
    lines = [
        f"# LoopLab v{version} Quick Card",
        f"Server: {'ONLINE' if reachable else 'OFFLINE'} ({endpoint}) | state={state_dir}",
        f"Studies: {studies_str} | contracts: {contracts_str} | templates: {templates_str} | gates: {gates_str}",
    ]
    if config_error:
        lines.append(f"Config warning: {config_error}")
    lines.extend([
        "Commands:",
        "  ll start <id> --preset heavy-gpu-ddp --contract <eval_id> [--domain ml]",
        "  ll submit --recipe <file.yaml> --preview   # dry-run DAG + extends/vars + path lint",
        "  ll submit --recipe <file.yaml> [--priority urgent|high|normal|low]",
        "  ll wait --study <id> --any [--on-stage fit] | ll status [id] [--telemetry] [--table]",
        "  ll compare [--study <id>] --vs <study:attempt> [--gate <gate_id>] [--table]",
        "  ll verdict evaluate <attempt> --gate <gate_id> [--vs <anchor>] [--record]",
        "  ll knowledge query <text> | ll report export <attempt> --format markdown",
        "  ll stage retry <attempt> --from <stage> | ll study compact | ll doctor",
    ])
    text = "\n".join(lines) + "\n"
    raw = text.encode("utf-8")
    if len(raw) > 1536:
        text = raw[:1532].decode("utf-8", errors="ignore").rstrip() + "...\n"
    return text
