"""Universal 1..N multi-arm StageDAG planner, previewer, and submitter for arbitrary topologies."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
from math import isfinite
from pathlib import Path
import re
from typing import Any

import yaml

from looplab.adapters.compute.accelerators import RESERVED_ACCELERATOR_FLAGS
from looplab.clients.sdk import LoopLabClient, Reply
from looplab.core.state_machine import stage_order
from looplab.protocol import dto as d
from looplab.runtime.workspace import (
    _load_workspace_snapshot_includes, checked_git_provenance, contained_path, lint_stage_argv_paths,
    relative_path, secure_regular,
)

RECIPE_SCHEMA_V23 = "looplab.recipe/v2.3"
RECIPE_SCHEMA_V25 = "looplab.recipe/v2.5"
_STRICT_RECIPE_SCHEMAS = frozenset({RECIPE_SCHEMA_V23, RECIPE_SCHEMA_V25})
_MAX_RECIPE_BYTES = 512 * 1024
_MAX_EXTENDS_DEPTH = 4
_ARM_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_RUNTIME_PLACEHOLDERS = frozenset({
    "looplab_out_dir", "looplab_stage_dir", "looplab_run_dir",
    "attempt_id", "study_id", "stage_id",
})
_RESERVED_FLAGS = frozenset({
    "--eval-contract-id", "--master-port", "--master-addr", "--rdzv-endpoint",
    *RESERVED_ACCELERATOR_FLAGS,
})
_NAMED_PRIORITIES: dict[str, int] = {
    "urgent": 500,
    "high": 200,
    "normal": 0,
    "low": -200,
}
_TOP_KEYS = frozenset({
    "schema_version", "study_id", "eval_contract_id", "common", "arms",
    "wave_id", "priority", "start_parked", "description",
    "extends", "vars", "snapshot_include",
})
_COMMON_KEYS = frozenset({
    "study_id", "eval_contract_id", "argv", "env", "accelerators", "gpus", "topology",
    "vendor", "model", "cpu_cores", "ram_mib", "gpu_indices", "quiet_host", "timeout_s",
    "preflight_argv", "eval_argv", "benchmark_argv", "parent_attempt_ids", "control_exp_id",
    "stages", "extra_stages", "stage_overrides", "wave_id", "priority", "start_parked",
    "scope_key", "contrast", "vars", "snapshot_include", "argv_append", "argv_remove",
    "host_id", "host_affinity", "node_reservation_mode", "quiet_host_mode",
})
_ARM_KEYS = frozenset({
    "arm_id", "arm", "argv", "overrides", "stage_overrides", "env", "accelerators", "gpus",
    "topology", "vendor", "model", "cpu_cores", "ram_mib", "gpu_indices", "quiet_host",
    "timeout_s", "preflight_argv", "eval_argv", "benchmark_argv", "parent_attempt_ids",
    "control_exp_id", "hypothesis_id", "stages", "extra_stages", "wave_id", "priority",
    "start_parked", "reuse_stages", "intervention", "contrast", "scope_key", "description",
    "vars", "argv_append", "argv_remove",
    "host_id", "host_affinity", "node_reservation_mode", "quiet_host_mode",
})
_STAGE_KEYS = frozenset({
    "id", "stage_id", "role", "argv", "needs", "inputs", "outputs", "resources",
    "timeout_s", "priority_boost", "optional", "cache", "cwd", "env",
    "evaluator_ref", "checkpoint", "argv_overrides", "overrides",
    "argv_append", "argv_remove", "durable_publish",
})
_RESOURCE_KEYS = frozenset({
    "cpu_cores", "cpus", "ram_mib", "accelerators", "accelerator_count",
    "gpus", "topology", "vendor", "accelerator_vendor", "model", "accelerator_model",
    "gpu_indices", "quiet_host", "reserve_node", "exclusive", "gang",
    "host_id", "host_affinity", "node_reservation_mode", "quiet_host_mode",
})


def parse_priority(value: str | int | None) -> int:
    """Parse a named priority ('urgent'|'high'|'normal'|'low') or integer in [-10000, 10000]."""
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError("Priority must be an integer or one of urgent, high, normal, low")
    if isinstance(value, int):
        if not -10000 <= value <= 10000:
            raise ValueError("Priority must be within [-10000, 10000]")
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _NAMED_PRIORITIES:
            return _NAMED_PRIORITIES[token]
        try:
            parsed = int(token)
        except ValueError as exc:
            raise ValueError(
                f"Unknown priority {value!r}; use urgent, high, normal, low, or an integer in [-10000, 10000]"
            ) from exc
        if not -10000 <= parsed <= 10000:
            raise ValueError("Priority must be within [-10000, 10000]")
        return parsed
    raise ValueError("Priority must be an integer or named level")


def _read_raw_recipe_file(path: Path) -> dict[str, Any]:
    resolved = Path(path)
    with secure_regular(resolved) as stream:
        raw = stream.read(_MAX_RECIPE_BYTES + 1)
    if len(raw) > _MAX_RECIPE_BYTES:
        raise ValueError(f"Recipe file {resolved.name} exceeds {_MAX_RECIPE_BYTES} bytes")
    text = raw.decode("utf-8")
    if resolved.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError("Recipe file must contain a top-level mapping")
    return data


def _locate_workspace_from_recipe_path(recipe_path: Path) -> Path | None:
    cur = recipe_path.resolve().parent
    for candidate in (cur, *cur.parents):
        if candidate.name == ".looplab":
            return candidate.parent
        if (candidate / ".looplab").is_dir() or (candidate / ".git").exists():
            return candidate
    return cur


def _resolve_template_path(ref: str, *, workspace: Path | None, base_dir: Path | None) -> Path:
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("Recipe 'extends' must be a non-empty template name or workspace-relative path")
    token = ref.strip()
    roots: list[Path] = []
    if workspace is not None:
        roots.append(Path(workspace).resolve())
    if base_dir is not None:
        b_root = Path(base_dir).resolve()
        if b_root not in roots:
            roots.append(b_root)
    if not roots:
        raise ValueError(
            f"Cannot resolve recipe extends={token!r} without a workspace path; pass workspace=... or load_recipe_file()"
        )
    for root in roots:
        # 1. Named template in <root>/.looplab/templates/<token>.{yaml,yml,json}
        if "/" not in token and "\\" not in token and ".." not in token:
            tpl_dir = root / ".looplab" / "templates"
            if tpl_dir.is_dir() and not tpl_dir.is_symlink():
                candidates = (
                    [tpl_dir / token]
                    if Path(token).suffix.lower() in {".yaml", ".yml", ".json"}
                    else [tpl_dir / f"{token}.yaml", tpl_dir / f"{token}.yml", tpl_dir / f"{token}.json"]
                )
                for cand in candidates:
                    if cand.is_file() and not cand.is_symlink():
                        return cand.resolve()
        # 2. Contained workspace-relative path
        try:
            rel_target = contained_path(root, token)
        except Exception:  # noqa: BLE001
            continue
        if rel_target.is_file() and not rel_target.is_symlink():
            return rel_target.resolve()
    raise ValueError(
        f"Recipe template {token!r} not found (searched .looplab/templates/{token}.yaml and workspace-relative paths)"
    )


def _merge_stage_override_maps(
    base_map: Mapping[str, Any] | None, child_map: Mapping[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for src in (base_map, child_map):
        if not isinstance(src, Mapping):
            continue
        for sid, patch in src.items():
            if not isinstance(patch, Mapping):
                raise ValueError(f"stage_overrides[{sid!r}] must be a mapping")
            sid_str = str(sid)
            if sid_str not in merged:
                merged[sid_str] = dict(patch)
                continue
            prev = merged[sid_str]
            prev_flags_only = bool(prev) and all(str(k).startswith("--") for k in prev)
            cur_flags_only = bool(patch) and all(str(k).startswith("--") for k in patch)
            if prev_flags_only and cur_flags_only:
                merged[sid_str] = {**prev, **dict(patch)}
            else:
                norm_prev = {"overrides": dict(prev)} if prev_flags_only else dict(prev)
                norm_cur = {"overrides": dict(patch)} if cur_flags_only else dict(patch)
                combined = dict(norm_prev)
                for k, v in norm_cur.items():
                    if k in {"overrides", "argv_overrides", "env", "resources", "durable_publish"} and isinstance(
                        v, Mapping,
                    ):
                        combined[k] = {**dict(combined.get(k) or {}), **dict(v)}
                    elif k in {"argv_append", "argv_remove"} and isinstance(v, (list, tuple)):
                        combined[k] = [*list(combined.get(k) or ()), *list(v)]
                    else:
                        combined[k] = v
                merged[sid_str] = combined
    return merged


def _merge_parent_child_recipe(parent: Mapping[str, Any], child: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(parent)
    merged.pop("extends", None)
    for k, v in child.items():
        if k in {"extends", "common", "vars", "snapshot_include"}:
            continue
        merged[k] = v
    p_vars = parent.get("vars") or {}
    c_vars = child.get("vars") or {}
    if not isinstance(p_vars, Mapping) or not isinstance(c_vars, Mapping):
        raise ValueError("Recipe 'vars' must be a mapping of variable names to scalar values")
    if p_vars or c_vars:
        merged["vars"] = {**dict(p_vars), **dict(c_vars)}
    p_inc = list(parent.get("snapshot_include") or ())
    c_inc = list(child.get("snapshot_include") or ())
    if p_inc or c_inc:
        merged["snapshot_include"] = list(dict.fromkeys([*p_inc, *c_inc]))

    p_common = parent.get("common") or {}
    c_common = child.get("common") or {}
    if not isinstance(p_common, Mapping) or not isinstance(c_common, Mapping):
        raise ValueError("recipe.common must be a mapping")
    if p_common or c_common:
        m_common: dict[str, Any] = {**dict(p_common), **dict(c_common)}
        if p_common.get("env") or c_common.get("env"):
            m_common["env"] = {**dict(p_common.get("env") or {}), **dict(c_common.get("env") or {})}
        if p_common.get("vars") or c_common.get("vars"):
            m_common["vars"] = {**dict(p_common.get("vars") or {}), **dict(c_common.get("vars") or {})}
        if p_common.get("stage_overrides") or c_common.get("stage_overrides"):
            m_common["stage_overrides"] = _merge_stage_override_maps(
                p_common.get("stage_overrides"), c_common.get("stage_overrides"),
            )
        if "stages" not in c_common and (p_common.get("extra_stages") or c_common.get("extra_stages")):
            m_common["extra_stages"] = [
                *list(p_common.get("extra_stages") or ()),
                *list(c_common.get("extra_stages") or ()),
            ]
        if p_common.get("snapshot_include") or c_common.get("snapshot_include"):
            m_common["snapshot_include"] = list(dict.fromkeys([
                *list(p_common.get("snapshot_include") or ()),
                *list(c_common.get("snapshot_include") or ()),
            ]))
        if p_common.get("argv_append") or c_common.get("argv_append"):
            m_common["argv_append"] = [
                *list(p_common.get("argv_append") or ()),
                *list(c_common.get("argv_append") or ()),
            ]
        if p_common.get("argv_remove") or c_common.get("argv_remove"):
            m_common["argv_remove"] = [
                *list(p_common.get("argv_remove") or ()),
                *list(c_common.get("argv_remove") or ()),
            ]
        merged["common"] = m_common
    merged["_used_template_features"] = True
    return merged


def _resolve_recipe_extends(
    data: Mapping[str, Any],
    *,
    workspace: Path | None = None,
    base_dir: Path | None = None,
    depth: int = 0,
    seen: tuple[Path, ...] = (),
) -> dict[str, Any]:
    raw_extends = data.get("extends")
    if raw_extends is None:
        return dict(data)
    if depth >= _MAX_EXTENDS_DEPTH:
        raise ValueError(f"Recipe template inheritance depth exceeds limit ({_MAX_EXTENDS_DEPTH})")
    parent_path = _resolve_template_path(str(raw_extends), workspace=workspace, base_dir=base_dir)
    if parent_path in seen:
        chain = " -> ".join(p.name for p in (*seen, parent_path))
        raise ValueError(f"Circular recipe template inheritance detected: {chain}")
    parent_raw = _read_raw_recipe_file(parent_path)
    parent_resolved = _resolve_recipe_extends(
        parent_raw,
        workspace=workspace or _locate_workspace_from_recipe_path(parent_path),
        base_dir=parent_path.parent,
        depth=depth + 1,
        seen=(*seen, parent_path),
    )
    return _merge_parent_child_recipe(parent_resolved, data)


def load_recipe_file(path: Path, *, workspace: Path | None = None) -> dict[str, Any]:
    """Load a YAML or JSON multi-arm recipe safely via secure_regular, resolving any extends template."""
    resolved = Path(path).resolve()
    data = _read_raw_recipe_file(resolved)
    inferred_ws = Path(workspace).resolve() if workspace is not None else _locate_workspace_from_recipe_path(resolved)
    return _resolve_recipe_extends(data, workspace=inferred_ws, base_dir=resolved.parent, seen=(resolved,))


def override_argv_flags(
    argv: Sequence[str], changes: Mapping[str, str | int | float | bool | None] | None,
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Safely patch long CLI flags on a structured argv vector without shell interpolation.

    Scalar str/int/float values set or replace ``--flag value`` (or ``--flag=value``).
    ``True`` enables a boolean switch ``--flag``; ``False`` or ``None`` removes ``--flag`` (and its scalar value).
    """
    if changes is None:
        return tuple(argv), {}
    if (
        not isinstance(changes, Mapping) or len(changes) > 64 or "--" in argv
        or any(not isinstance(arg, str) for arg in argv)
    ):
        raise ValueError("Expected bounded scalar flags before any '--' argument separator")
    if not changes:
        return tuple(argv), {}
    result = list(argv)
    if result and Path(result[0]).name in {"sh", "bash", "dash", "zsh", "ksh"} and any(
        arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:] for arg in result[1:]
    ):
        raise ValueError("Cannot apply structured argv overrides to an inline shell -c command")
    applied: dict[str, str] = {}
    for flag, value in changes.items():
        if (
            not isinstance(flag, str)
            or not re.fullmatch(r"--[a-zA-Z][a-zA-Z0-9_-]{0,95}", flag)
            or flag.replace("_", "-") in _RESERVED_FLAGS
        ):
            raise ValueError(f"Invalid or reserved override option {flag!r}")
        normalized = flag.replace("_", "-")
        if any(
            arg.partition("=")[0].replace("_", "-") == normalized and arg.partition("=")[0] != flag
            for arg in result
        ):
            raise ValueError(f"Option spelling {flag!r} conflicts with an existing underscore/hyphen variant")
        positions = [i for i, arg in enumerate(result) if arg.partition("=")[0] == flag]
        if len(positions) > 1:
            raise ValueError(f"Duplicate option {flag!r} in template argv")

        if type(value) is bool:
            if value:
                if positions:
                    idx = positions[0]
                    if "=" in result[idx]:
                        result[idx] = flag
                    elif idx + 1 < len(result) and result[idx + 1].lower() in {"true", "false"}:
                        result[idx:idx + 2] = [flag]
                else:
                    result.append(flag)
                applied[flag] = "true"
            else:
                if positions:
                    idx = positions[0]
                    if "=" in result[idx]:
                        del result[idx:idx + 1]
                    elif idx + 1 < len(result) and result[idx + 1].lower() in {"true", "false"}:
                        del result[idx:idx + 2]
                    else:
                        del result[idx:idx + 1]
                applied[flag] = "false"
            continue

        if value is None:
            if positions:
                idx = positions[0]
                if "=" in result[idx]:
                    del result[idx:idx + 1]
                elif idx + 1 < len(result) and not result[idx + 1].startswith("--"):
                    del result[idx:idx + 2]
                else:
                    del result[idx:idx + 1]
            applied[flag] = "null"
            continue

        if (
            type(value) not in {str, int, float}
            or (type(value) is float and not isfinite(value))
            or not str(value).strip() or str(value).startswith("--") or len(str(value)) > 512
            or any(ord(ch) < 32 for ch in str(value))
        ):
            raise ValueError(f"Invalid or reserved override option {flag!r}")
        str_val = str(value)
        if positions:
            idx = positions[0]
            width = 1 if "=" in result[idx] else 2
            if idx == 0 or (width == 2 and (idx + 1 == len(result) or result[idx + 1].startswith("--"))):
                raise ValueError(f"Flag {flag!r} in template argv has no scalar value")
            result[idx:idx + width] = [f"{flag}={str_val}"] if width == 1 else [flag, str_val]
        else:
            result.extend((flag, str_val))
        applied[flag] = str_val
    return tuple(result), applied


def _apply_argv_remove_and_append(
    argv: Sequence[str],
    *,
    argv_remove: Sequence[str] = (),
    argv_append: Sequence[str] = (),
) -> tuple[str, ...]:
    result = list(argv)
    for tok in argv_remove:
        s_tok = str(tok)
        if s_tok.replace("_", "-") in _RESERVED_FLAGS:
            raise ValueError(f"Cannot modify reserved option {s_tok!r} in argv_remove")
        if s_tok.startswith("--") and "=" not in s_tok:
            idx = 0
            while idx < len(result):
                head, sep, _ = result[idx].partition("=")
                if head == s_tok:
                    if sep:
                        del result[idx:idx + 1]
                    elif idx + 1 < len(result) and not result[idx + 1].startswith("--"):
                        del result[idx:idx + 2]
                    else:
                        del result[idx:idx + 1]
                else:
                    idx += 1
        else:
            result = [item for item in result if item != s_tok]
    for tok in argv_append:
        s_tok = str(tok)
        if not s_tok or "\0" in s_tok:
            raise ValueError("argv_append entries must be non-empty strings without NUL bytes")
        if s_tok.partition("=")[0].replace("_", "-") in _RESERVED_FLAGS:
            raise ValueError(f"Cannot append reserved option {s_tok!r} in argv_append")
        result.append(s_tok)
    return tuple(result)


def build_arm_resources(
    *,
    accelerators: int = 0,
    topology: str | None = None,
    vendor: str | None = None,
    model: str | None = None,
    cpu_cores: int = 1,
    ram_mib: int = 0,
    gpu_indices: Sequence[int] = (),
    quiet_host: bool = False,
    exclusive: bool = False,
    gang: int | bool | None = None,
    host_id: str | None = None,
    node_reservation_mode: str | None = None,
    host_affinity: str | None = None,
) -> d.ResourceSpec:
    """Construct a cooperative/cluster-compatible ResourceSpec (using reserve_node rather than L0 exclusive)."""
    if cpu_cores < 0 or ram_mib < 0 or accelerators < 0:
        raise ValueError("Resource quantities must be nonnegative")
    topo = topology.strip() if isinstance(topology, str) and topology.strip() else None
    groups = d.ResourceSpec(topology=topo).gpu_groups if topo else ()
    count = accelerators
    if groups:
        topo_total = sum(groups)
        if count == 0:
            count = topo_total
        elif count != topo_total:
            raise ValueError(f"accelerators={count} conflicts with topology={topo!r} (sum={topo_total})")
    if topo and topo.lower() == "cpu" and count != 0:
        raise ValueError("topology='cpu' conflicts with nonzero accelerators")
    indices = tuple(int(i) for i in gpu_indices)
    if indices and count == 0:
        count = len(indices)
    resolved_vendor = None
    if count > 0:
        raw_vendor = (vendor or "nvidia").lower()
        resolved_vendor = "amd" if raw_vendor == "rocm" else raw_vendor
    resolved_gang: int | bool = (
        gang if gang is not None else (count if (count > 1 and len(groups) <= 1) else False)
    )
    clean_host_id = host_id.strip() if isinstance(host_id, str) and host_id.strip() else None
    clean_mode = (
        node_reservation_mode.strip()
        if isinstance(node_reservation_mode, str) and node_reservation_mode.strip()
        else None
    )
    clean_affinity = (
        host_affinity.strip()
        if isinstance(host_affinity, str) and host_affinity.strip()
        else None
    )
    return d.ResourceSpec(
        cpu_cores=cpu_cores,
        ram_mib=ram_mib,
        accelerator_vendor=resolved_vendor,
        accelerator_model=model,
        accelerator_count=count,
        gang=resolved_gang,
        topology=topo,
        exclusive=bool(exclusive),
        reserve_node=bool(quiet_host),
        gpu_indices=indices,
        host_id=clean_host_id,
        node_reservation_mode=clean_mode,
        host_affinity=clean_affinity,
    )


def _parse_gpu_indices(raw: Any) -> tuple[int, ...]:
    if raw is None or raw == () or raw == []:
        return ()
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if not all(p.isdigit() for p in parts):
            raise ValueError("gpu_indices must be comma-separated nonnegative integers")
        return tuple(int(p) for p in parts)
    if isinstance(raw, int):
        return ()
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        if any(isinstance(x, bool) or not isinstance(x, int) or x < 0 for x in raw):
            raise ValueError("gpu_indices must contain nonnegative integers")
        return tuple(int(x) for x in raw)
    raise ValueError("Invalid gpu_indices format")


def _resources_from_mapping(raw: Mapping[str, Any], *, strict: bool) -> d.ResourceSpec:
    if not isinstance(raw, Mapping):
        raise ValueError("Stage resources must be a mapping")
    unknown = sorted(set(raw) - _RESOURCE_KEYS)
    if unknown and strict:
        raise ValueError(f"Unknown keys in stage resources: {unknown}")
    raw_indices = raw.get("gpu_indices")
    indices = _parse_gpu_indices(raw_indices)
    accel_raw = raw.get(
        "accelerators",
        raw.get("accelerator_count", raw.get("gpus") if isinstance(raw.get("gpus"), int) else 0),
    )
    if isinstance(accel_raw, bool) or not isinstance(accel_raw, int):
        raise ValueError("Stage accelerators must be a nonnegative integer")
    return build_arm_resources(
        accelerators=accel_raw,
        topology=raw.get("topology"),
        vendor=raw.get("vendor", raw.get("accelerator_vendor")),
        model=raw.get("model", raw.get("accelerator_model")),
        cpu_cores=int(raw.get("cpu_cores", raw.get("cpus", 1))),
        ram_mib=int(raw.get("ram_mib", 0)),
        gpu_indices=indices,
        quiet_host=bool(raw.get("quiet_host", raw.get("reserve_node", False))),
        exclusive=bool(raw.get("exclusive", False)),
        gang=raw.get("gang"),
        host_id=raw.get("host_id"),
        node_reservation_mode=raw.get("node_reservation_mode", raw.get("quiet_host_mode")),
        host_affinity=raw.get("host_affinity"),
    )


def _coerce_vars_map(raw: Mapping[str, Any] | None) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("Recipe 'vars' must be a mapping")
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,63}", k):
            raise ValueError(f"Invalid template variable name {k!r}")
        if type(v) not in {str, int, float, bool} or (type(v) is float and not isfinite(v)):
            raise ValueError(f"Template variable {k!r} must have a finite scalar value")
        out[k] = "true" if v is True else ("false" if v is False else str(v))
    return out


def _substitute_vars_text(
    text: str,
    vars_map: Mapping[str, str],
    *,
    strict_vars: bool = False,
    context_label: str = "",
) -> str:
    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in vars_map:
            return vars_map[name]
        if name in _RUNTIME_PLACEHOLDERS:
            return match.group(0)
        if strict_vars:
            where = f" in {context_label}" if context_label else ""
            raise ValueError(f"Unresolved template variable '{{{name}}}'{where}")
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, text)


def _substitute_arm_id(text: str, arm_id: str) -> str:
    return text.replace("{arm_id}", arm_id)


def _substitute_argv(
    argv: Sequence[str],
    arm_id: str,
    *,
    vars_map: Mapping[str, str] | None = None,
    strict_vars: bool = False,
    context_label: str = "",
) -> tuple[str, ...]:
    merged_vars = {"arm_id": arm_id, **dict(vars_map or {})}
    out: list[str] = []
    for idx, tok in enumerate(argv):
        is_inline_code = idx > 0 and str(argv[idx - 1]) == "-c"
        out.append(
            _substitute_vars_text(
                str(tok),
                merged_vars,
                strict_vars=(strict_vars and not is_inline_code),
                context_label=context_label,
            )
        )
    return tuple(out)


def _substitute_env(
    env: Mapping[str, Any],
    arm_id: str,
    *,
    vars_map: Mapping[str, str] | None = None,
    strict_vars: bool = False,
    context_label: str = "",
) -> dict[str, str]:
    merged_vars = {"arm_id": arm_id, **dict(vars_map or {})}
    return {
        str(k): _substitute_vars_text(str(v), merged_vars, strict_vars=strict_vars, context_label=context_label)
        for k, v in env.items()
    }


def _substitute_override_values(
    overrides: Mapping[str, Any],
    vars_map: Mapping[str, str],
    *,
    strict_vars: bool = False,
    context_label: str = "",
) -> dict[str, Any]:
    resolved: dict[str, Any] = {}
    for k, v in overrides.items():
        if isinstance(v, str):
            resolved[str(k)] = _substitute_vars_text(v, vars_map, strict_vars=strict_vars, context_label=context_label)
        else:
            resolved[str(k)] = v
    return resolved


@dataclass(frozen=True, slots=True)
class ArmSpec:
    arm_id: str
    argv: tuple[str, ...] = ()
    overrides: Mapping[str, str | int | float | bool | None] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    accelerators: int = 0
    topology: str | None = None
    vendor: str | None = None
    model: str | None = None
    cpu_cores: int = 1
    ram_mib: int = 0
    gpu_indices: tuple[int, ...] = ()
    quiet_host: bool = False
    timeout_s: float = 3600.0
    preflight_argv: tuple[str, ...] = ()
    eval_argv: tuple[str, ...] = ()
    benchmark_argv: tuple[str, ...] = ()
    parent_attempt_ids: tuple[str, ...] = ()
    control_exp_id: str | None = None
    hypothesis_id: str | None = None
    stages: tuple[Mapping[str, Any], ...] = ()
    stage_overrides: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    wave_id: str | None = None
    priority: int = 0
    start_parked: bool = False
    reuse_stages: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    intervention: str = ""
    contrast: str | None = None
    scope_key: str | None = None
    vars: Mapping[str, str] = field(default_factory=dict)
    strict_vars: bool = False
    argv_append: tuple[str, ...] = ()
    argv_remove: tuple[str, ...] = ()
    host_id: str | None = None
    host_affinity: str | None = None
    node_reservation_mode: str | None = None


@dataclass(frozen=True, slots=True)
class MultiArmRecipe:
    study_id: str
    eval_contract_id: str
    arms: tuple[ArmSpec, ...]
    schema_version: str | None = None
    ignored_keys: tuple[str, ...] = ()
    snapshot_include: tuple[str, ...] = ()


def _infer_stage_role(stage_id: str) -> str:
    lowered = stage_id.lower()
    if lowered in {"preflight", "prepare", "fit", "eval", "score", "postprocess", "benchmark"}:
        return lowered
    if lowered in {"train", "training"}:
        return "fit"
    if lowered in {"prep", "data", "preprocess"}:
        return "prepare"
    if lowered in {"bench", "latency", "sla"}:
        return "benchmark"
    return "postprocess"


def _compile_v23_stages(arm: ArmSpec, *, strict: bool, study_id: str = "") -> tuple[d.StageSpec, ...]:
    compiled: list[d.StageSpec] = []
    stage_override_map = dict(arm.stage_overrides or {})
    vars_map: dict[str, str] = {"arm_id": arm.arm_id, **({"study_id": study_id} if study_id else {}), **dict(arm.vars)}
    strict_vars = bool(arm.strict_vars)
    default_override_target: str | None = None
    if arm.overrides or arm.argv_append or arm.argv_remove:
        for raw_stage in arm.stages:
            sid = str(raw_stage.get("id") or raw_stage.get("stage_id") or "").strip()
            role = str(raw_stage.get("role") or _infer_stage_role(sid))
            if role == "fit":
                default_override_target = sid
                break
        if default_override_target is None:
            for raw_stage in arm.stages:
                sid = str(raw_stage.get("id") or raw_stage.get("stage_id") or "").strip()
                role = str(raw_stage.get("role") or _infer_stage_role(sid))
                if role != "score" and raw_stage.get("argv"):
                    default_override_target = sid
                    break

    known_stage_ids: set[str] = set()
    for raw_stage in arm.stages:
        if not isinstance(raw_stage, Mapping):
            raise ValueError(f"Arm {arm.arm_id!r} stages must contain mappings")
        if strict:
            unknown = sorted(set(raw_stage) - _STAGE_KEYS)
            if unknown:
                raise ValueError(f"Unknown keys in stage definition: {unknown}")
        stage_id = str(raw_stage.get("id") or raw_stage.get("stage_id") or "").strip()
        if not stage_id:
            raise ValueError(f"Arm {arm.arm_id!r} has a stage without 'id' or 'stage_id'")
        known_stage_ids.add(stage_id)
        ctx_lbl = f"arm {arm.arm_id!r} stage {stage_id!r}"
        merged = dict(raw_stage)
        stage_patch = stage_override_map.get(stage_id)
        extra_flag_overrides: dict[str, Any] = {}
        extra_argv_append: list[str] = []
        extra_argv_remove: list[str] = []
        if stage_patch is not None:
            if not isinstance(stage_patch, Mapping):
                raise ValueError(f"Arm {arm.arm_id!r} stage_overrides[{stage_id!r}] must be a mapping")
            if stage_patch and all(str(k).startswith("--") for k in stage_patch):
                extra_flag_overrides.update(stage_patch)
            else:
                if strict:
                    bad_patch = sorted(set(stage_patch) - _STAGE_KEYS)
                    if bad_patch:
                        raise ValueError(f"Unknown keys in stage_overrides[{stage_id!r}]: {bad_patch}")
                for key, val in stage_patch.items():
                    if key in {"overrides", "argv_overrides"} and isinstance(val, Mapping):
                        extra_flag_overrides.update(val)
                    elif key == "env" and isinstance(val, Mapping):
                        merged["env"] = {**dict(merged.get("env") or {}), **dict(val)}
                    elif key == "resources" and isinstance(val, Mapping):
                        merged["resources"] = {**dict(merged.get("resources") or {}), **dict(val)}
                    elif key == "durable_publish" and isinstance(val, Mapping):
                        merged["durable_publish"] = {**dict(merged.get("durable_publish") or {}), **dict(val)}
                    elif key == "argv_append":
                        if isinstance(val, str) or not isinstance(val, Sequence):
                            raise ValueError(f"Arm {arm.arm_id!r} stage_overrides[{stage_id!r}].argv_append must be a list")
                        extra_argv_append.extend(str(x) for x in val)
                    elif key == "argv_remove":
                        if isinstance(val, str) or not isinstance(val, Sequence):
                            raise ValueError(f"Arm {arm.arm_id!r} stage_overrides[{stage_id!r}].argv_remove must be a list")
                        extra_argv_remove.extend(str(x) for x in val)
                    else:
                        merged[key] = val

        role = str(merged.get("role") or _infer_stage_role(stage_id))
        raw_argv = merged.get("argv", ())
        if isinstance(raw_argv, str) or not isinstance(raw_argv, Sequence):
            raise ValueError(f"Arm {arm.arm_id!r} stage {stage_id!r} argv must be a list of strings")
        argv = _substitute_argv(raw_argv, arm.arm_id, vars_map=vars_map, strict_vars=strict_vars, context_label=ctx_lbl)
        flag_overrides: dict[str, Any] = {}
        if isinstance(merged.get("overrides"), Mapping):
            flag_overrides.update(merged["overrides"])
        if isinstance(merged.get("argv_overrides"), Mapping):
            flag_overrides.update(merged["argv_overrides"])
        if stage_id == default_override_target and arm.overrides:
            flag_overrides.update(arm.overrides)
        flag_overrides.update(extra_flag_overrides)
        if flag_overrides:
            flag_overrides = _substitute_override_values(
                flag_overrides, vars_map, strict_vars=strict_vars, context_label=ctx_lbl,
            )
        applied_overrides: dict[str, str] = {}
        if flag_overrides:
            if role == "score":
                raise ValueError(f"Arm {arm.arm_id!r} score stage {stage_id!r} cannot accept argv overrides")
            argv, applied_overrides = override_argv_flags(argv, flag_overrides)

        stage_removes: list[str] = []
        if merged.get("argv_remove") is not None:
            raw_rem = merged["argv_remove"]
            if isinstance(raw_rem, str) or not isinstance(raw_rem, Sequence):
                raise ValueError(f"Arm {arm.arm_id!r} stage {stage_id!r} argv_remove must be a list")
            stage_removes.extend(str(x) for x in raw_rem)
        if stage_id == default_override_target and arm.argv_remove:
            stage_removes.extend(arm.argv_remove)
        stage_removes.extend(extra_argv_remove)

        stage_appends: list[str] = []
        if merged.get("argv_append") is not None:
            raw_app = merged["argv_append"]
            if isinstance(raw_app, str) or not isinstance(raw_app, Sequence):
                raise ValueError(f"Arm {arm.arm_id!r} stage {stage_id!r} argv_append must be a list")
            stage_appends.extend(str(x) for x in raw_app)
        if stage_id == default_override_target and arm.argv_append:
            stage_appends.extend(arm.argv_append)
        stage_appends.extend(extra_argv_append)

        if stage_removes or stage_appends:
            if role == "score":
                raise ValueError(f"Arm {arm.arm_id!r} score stage {stage_id!r} cannot accept argv_append/argv_remove")
            sub_removes = _substitute_argv(
                stage_removes, arm.arm_id, vars_map=vars_map, strict_vars=strict_vars, context_label=ctx_lbl,
            )
            sub_appends = _substitute_argv(
                stage_appends, arm.arm_id, vars_map=vars_map, strict_vars=strict_vars, context_label=ctx_lbl,
            )
            argv = _apply_argv_remove_and_append(argv, argv_remove=sub_removes, argv_append=sub_appends)

        if role == "score":
            if argv:
                raise ValueError(f"Arm {arm.arm_id!r} score stage {stage_id!r} cannot contain user argv")
            if not merged.get("evaluator_ref"):
                raise ValueError(f"Arm {arm.arm_id!r} score stage {stage_id!r} requires evaluator_ref")
        elif not argv:
            raise ValueError(f"Arm {arm.arm_id!r} stage {stage_id!r} requires nonempty argv")

        raw_res = merged.get("resources")
        if isinstance(raw_res, d.ResourceSpec):
            resources = raw_res
        elif raw_res is not None:
            if not isinstance(raw_res, Mapping):
                raise ValueError("Stage resources must be a mapping")
            res_map = dict(raw_res)
            if arm.host_id and "host_id" not in res_map:
                res_map["host_id"] = arm.host_id
            if arm.host_affinity and "host_affinity" not in res_map:
                res_map["host_affinity"] = arm.host_affinity
            if (
                arm.node_reservation_mode
                and "node_reservation_mode" not in res_map
                and "quiet_host_mode" not in res_map
            ):
                res_map["node_reservation_mode"] = arm.node_reservation_mode
            resources = _resources_from_mapping(res_map, strict=strict)
        else:
            resources = d.ResourceSpec(
                cpu_cores=max(1, arm.cpu_cores),
                ram_mib=arm.ram_mib,
                host_id=arm.host_id,
                host_affinity=arm.host_affinity,
                node_reservation_mode=arm.node_reservation_mode,
            )

        raw_timeout = merged.get("timeout_s", arm.timeout_s)
        timeout_s = float(raw_timeout) if raw_timeout is not None else None
        if timeout_s is not None and (not isfinite(timeout_s) or not 0 < timeout_s <= 604800):
            raise ValueError(f"Arm {arm.arm_id!r} stage {stage_id!r} timeout_s must be in (0, 604800]")

        inherited_arm_env = {} if (role == "score" or merged.get("evaluator_ref")) else dict(arm.env)
        stage_env = _substitute_env(
            {**inherited_arm_env, **dict(merged.get("env") or {})},
            arm.arm_id,
            vars_map=vars_map,
            strict_vars=strict_vars,
            context_label=ctx_lbl,
        )
        needs = tuple(str(dep) for dep in (merged.get("needs") or ()))
        inputs = {
            str(k): _substitute_vars_text(str(v), vars_map, strict_vars=strict_vars, context_label=ctx_lbl)
            for k, v in dict(merged.get("inputs") or {}).items()
        }
        outputs = {
            str(k): _substitute_vars_text(str(v), vars_map, strict_vars=strict_vars, context_label=ctx_lbl)
            for k, v in dict(merged.get("outputs") or {}).items()
        }
        raw_pub = merged.get("durable_publish")
        if raw_pub is not None and not isinstance(raw_pub, Mapping):
            raise ValueError(f"Arm {arm.arm_id!r} stage {stage_id!r} durable_publish must be a mapping")
        pub_vars = {**vars_map, "stage_id": stage_id}
        durable_publish: dict[str, str | tuple[str, ...]] = {}
        for k, v in dict(raw_pub or {}).items():
            if isinstance(v, (list, tuple)):
                if not v or any(not isinstance(it, str) or not it.strip() for it in v):
                    raise ValueError(
                        f"Arm {arm.arm_id!r} stage {stage_id!r} durable_publish[{k!r}] must contain non-empty paths"
                    )
                durable_publish[str(k)] = tuple(
                    _substitute_vars_text(str(it), pub_vars, strict_vars=strict_vars, context_label=ctx_lbl)
                    for it in v
                )
            elif isinstance(v, str):
                durable_publish[str(k)] = _substitute_vars_text(
                    v, pub_vars, strict_vars=strict_vars, context_label=ctx_lbl,
                )
            else:
                raise ValueError(
                    f"Arm {arm.arm_id!r} stage {stage_id!r} durable_publish[{k!r}] must be a path or list of paths"
                )
        cwd_val = _substitute_vars_text(
            str(merged.get("cwd", ".")), vars_map, strict_vars=strict_vars, context_label=ctx_lbl,
        )
        raw_eval_ref = merged.get("evaluator_ref")
        eval_ref_val = (
            _substitute_vars_text(str(raw_eval_ref), vars_map, strict_vars=strict_vars, context_label=ctx_lbl)
            if raw_eval_ref is not None else None
        )
        raw_cache = str(merged.get("cache", "disabled"))
        cache_mode = "disabled" if raw_cache == "none" else raw_cache
        if cache_mode not in {"hermetic", "declared", "disabled"}:
            raise ValueError(
                f"Arm {arm.arm_id!r} stage {stage_id!r} invalid cache policy {raw_cache!r}; "
                "use hermetic, declared, or disabled"
            )
        spec = d.StageSpec(
            stage_id=stage_id,
            role=role,
            argv=argv,
            needs=needs,
            inputs=inputs,
            outputs=outputs,
            argv_overrides=applied_overrides,
            env=stage_env,
            cwd=cwd_val,
            cache=cache_mode,
            resources=resources,
            timeout_s=timeout_s,
            checkpoint=dict(merged.get("checkpoint") or {}),
            evaluator_ref=eval_ref_val,
            optional=bool(merged.get("optional", False)),
            priority_boost=parse_priority(merged.get("priority_boost", 0)),
            durable_publish=durable_publish,
        )
        if not spec.valid_environment():
            raise ValueError(f"Arm {arm.arm_id!r} stage {stage_id!r} contains forbidden environment keys")
        compiled.append(spec)

    if unknown_overrides := sorted(set(stage_override_map) - known_stage_ids):
        raise ValueError(f"Arm {arm.arm_id!r} stage_overrides reference unknown stages: {unknown_overrides}")
    if unknown_reused := sorted(set(arm.reuse_stages) - known_stage_ids):
        raise ValueError(f"Arm {arm.arm_id!r} reuse_stages reference unknown stages: {unknown_reused}")
    # Validate acyclicity and declared stage:<dep>/<output> bindings cleanly in memory.
    specs_tuple = tuple(compiled)
    stage_order(specs_tuple)
    by_id = {spec.stage_id: spec for spec in specs_tuple}

    def ancestors(stage_id: str) -> set[str]:
        seen: set[str] = set()
        stack = list(by_id[stage_id].needs)
        while stack:
            cur = stack.pop()
            if cur not in seen:
                seen.add(cur)
                if cur in by_id:
                    stack.extend(by_id[cur].needs)
        return seen

    for spec in specs_tuple:
        stage_ancestors = ancestors(spec.stage_id)
        for binding in spec.inputs.values():
            if binding.startswith("stage:"):
                producer_id, sep, output_name = binding.removeprefix("stage:").partition("/")
                producer = by_id.get(producer_id)
                if not sep or producer is None or output_name not in producer.outputs:
                    raise ValueError(
                        f"Arm {arm.arm_id!r} stage {spec.stage_id!r} input {binding!r} "
                        "does not match a declared stage output"
                    )
                if producer_id not in stage_ancestors:
                    raise ValueError(
                        f"Arm {arm.arm_id!r} stage {spec.stage_id!r} consumes {binding!r} "
                        f"without depending on {producer_id!r}"
                    )
    return specs_tuple


def plan_multi_arm(
    recipe: MultiArmRecipe | Mapping[str, Any], *, workspace: Path | None = None,
) -> dict[str, tuple[d.StageSpec, ...]]:
    """Compile 1..N experimental arms into validated StageSpec DAGs with collision checks."""
    parsed = _coerce_recipe(recipe, workspace=workspace)
    if not parsed.arms:
        raise ValueError("Multi-arm recipe requires at least one arm")
    strict = parsed.schema_version in _STRICT_RECIPE_SCHEMAS
    seen_ids: set[str] = set()
    planned: dict[str, tuple[d.StageSpec, ...]] = {}
    for arm in parsed.arms:
        if not _ARM_ID.fullmatch(arm.arm_id):
            raise ValueError(f"Invalid arm_id {arm.arm_id!r}")
        if arm.arm_id in seen_ids:
            raise ValueError(f"Duplicate arm_id {arm.arm_id!r}")
        seen_ids.add(arm.arm_id)
        if arm.stages:
            planned[arm.arm_id] = _compile_v23_stages(arm, strict=strict, study_id=parsed.study_id)
            continue
        if not arm.argv:
            raise ValueError(f"Arm {arm.arm_id!r} requires a nonempty fit argv or explicit stages list")
        if not isfinite(arm.timeout_s) or not 0 < arm.timeout_s <= 604800:
            raise ValueError(f"Arm {arm.arm_id!r} timeout_s must be in (0, 604800]")
        vars_map = {"arm_id": arm.arm_id, "study_id": parsed.study_id, **dict(arm.vars)}
        ctx_lbl = f"arm {arm.arm_id!r}"
        substituted_argv = _substitute_argv(
            arm.argv, arm.arm_id, vars_map=vars_map, strict_vars=arm.strict_vars, context_label=ctx_lbl,
        )
        substituted_env = _substitute_env(
            arm.env, arm.arm_id, vars_map=vars_map, strict_vars=arm.strict_vars, context_label=ctx_lbl,
        )
        sub_overrides = _substitute_override_values(
            arm.overrides, vars_map, strict_vars=arm.strict_vars, context_label=ctx_lbl,
        )
        fit_argv, applied_overrides = override_argv_flags(substituted_argv, sub_overrides)
        if arm.argv_remove or arm.argv_append:
            sub_rem = _substitute_argv(
                arm.argv_remove, arm.arm_id, vars_map=vars_map, strict_vars=arm.strict_vars, context_label=ctx_lbl,
            )
            sub_app = _substitute_argv(
                arm.argv_append, arm.arm_id, vars_map=vars_map, strict_vars=arm.strict_vars, context_label=ctx_lbl,
            )
            fit_argv = _apply_argv_remove_and_append(fit_argv, argv_remove=sub_rem, argv_append=sub_app)
        fit_resources = build_arm_resources(
            accelerators=arm.accelerators,
            topology=arm.topology,
            vendor=arm.vendor,
            model=arm.model,
            cpu_cores=arm.cpu_cores,
            ram_mib=arm.ram_mib,
            gpu_indices=arm.gpu_indices,
            quiet_host=arm.quiet_host,
            host_id=arm.host_id,
            node_reservation_mode=arm.node_reservation_mode,
            host_affinity=arm.host_affinity,
        )
        stages: list[d.StageSpec] = []
        fit_needs: tuple[str, ...] = ()
        if arm.preflight_argv:
            stages.append(d.StageSpec(
                "preflight", "preflight", _substitute_argv(arm.preflight_argv, arm.arm_id),
                env=dict(substituted_env),
                resources=d.ResourceSpec(cpu_cores=max(1, arm.cpu_cores), host_id=arm.host_id),
                timeout_s=min(arm.timeout_s, 1800.0),
                outputs={"preflight": "preflight.json"},
            ))
            fit_needs = ("preflight",)
        stages.append(d.StageSpec(
            "fit", "fit", fit_argv,
            needs=fit_needs,
            argv_overrides=applied_overrides,
            env=dict(substituted_env),
            resources=fit_resources,
            timeout_s=arm.timeout_s,
            outputs={"model": "model.json"} if (arm.eval_argv or arm.benchmark_argv) else {},
        ))
        if arm.eval_argv:
            stages.append(d.StageSpec(
                "eval", "postprocess", _substitute_argv(arm.eval_argv, arm.arm_id),
                needs=("fit",),
                inputs={"model": "stage:fit/model"},
                env=dict(substituted_env),
                resources=fit_resources,
                timeout_s=min(arm.timeout_s, 7200.0),
            ))
        if arm.benchmark_argv:
            bench_indices = arm.gpu_indices[:1] if arm.gpu_indices else ()
            bench_res = build_arm_resources(
                accelerators=1 if fit_resources.accelerator_count > 0 else 0,
                vendor=arm.vendor,
                model=arm.model,
                cpu_cores=max(1, arm.cpu_cores),
                ram_mib=arm.ram_mib,
                gpu_indices=bench_indices,
                quiet_host=arm.quiet_host,
                host_id=arm.host_id,
                node_reservation_mode=arm.node_reservation_mode,
                host_affinity=arm.host_affinity,
            )
            bench_needs = ("fit", "eval") if arm.eval_argv else ("fit",)
            stages.append(d.StageSpec(
                "benchmark", "benchmark", _substitute_argv(arm.benchmark_argv, arm.arm_id),
                needs=bench_needs,
                inputs={"model": "stage:fit/model"},
                env=dict(substituted_env),
                resources=bench_res,
                timeout_s=min(arm.timeout_s, 1800.0),
            ))
        for stage in stages:
            if not stage.valid_environment():
                raise ValueError(f"Arm {arm.arm_id!r} stage {stage.stage_id!r} contains forbidden environment keys")
        planned[arm.arm_id] = tuple(stages)
    return planned


def _merge_extra_stages(
    base_stages: Sequence[Mapping[str, Any]], extra_stages: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    if not extra_stages:
        return tuple(base_stages)
    merged: list[Mapping[str, Any]] = [dict(s) for s in base_stages]
    idx_by_id: dict[str, int] = {}
    for i, s in enumerate(merged):
        sid = str(s.get("id") or s.get("stage_id") or "").strip()
        if sid:
            idx_by_id[sid] = i
    for extra in extra_stages:
        if not isinstance(extra, Mapping):
            raise ValueError("extra_stages entries must be stage mappings")
        sid = str(extra.get("id") or extra.get("stage_id") or "").strip()
        if sid and sid in idx_by_id:
            merged[idx_by_id[sid]] = dict(extra)
        else:
            if sid:
                idx_by_id[sid] = len(merged)
            merged.append(dict(extra))
    return tuple(merged)


def _coerce_recipe(
    recipe: MultiArmRecipe | Mapping[str, Any], *, workspace: Path | None = None,
) -> MultiArmRecipe:
    if isinstance(recipe, MultiArmRecipe):
        return recipe
    if not isinstance(recipe, Mapping):
        raise ValueError("Recipe must be a MultiArmRecipe or mapping")
    had_extends = "extends" in recipe or bool(recipe.get("_used_template_features"))
    if "extends" in recipe:
        resolved_map = _resolve_recipe_extends(recipe, workspace=workspace)
    else:
        resolved_map = dict(recipe)
    used_templates_or_vars = bool(resolved_map.pop("_used_template_features", False)) or had_extends or (
        "vars" in resolved_map
    )
    raw_schema = resolved_map.get("schema_version")
    if raw_schema is not None and raw_schema not in _STRICT_RECIPE_SCHEMAS:
        raise ValueError(
            f"Unsupported recipe schema_version {raw_schema!r}; expected {RECIPE_SCHEMA_V23!r} or {RECIPE_SCHEMA_V25!r}"
        )
    strict = raw_schema in _STRICT_RECIPE_SCHEMAS
    ignored: list[str] = []
    if top_unknown := sorted(set(resolved_map) - _TOP_KEYS):
        if strict:
            raise ValueError(f"Unknown top-level recipe keys: {top_unknown}")
        ignored.extend(top_unknown)
    common = resolved_map.get("common", {})
    if not isinstance(common, Mapping):
        raise ValueError("recipe.common must be a mapping")
    if common_unknown := sorted(set(common) - _COMMON_KEYS):
        if strict:
            raise ValueError(f"Unknown keys in recipe.common: {common_unknown}")
        ignored.extend(f"common.{k}" for k in common_unknown)
    if "vars" in common:
        used_templates_or_vars = True
    top_vars = _coerce_vars_map(resolved_map.get("vars"))
    common_vars = _coerce_vars_map(common.get("vars"))
    base_vars = {**top_vars, **common_vars}

    raw_study_id = str(resolved_map.get("study_id") or common.get("study_id") or "").strip()
    raw_contract_id = str(resolved_map.get("eval_contract_id") or common.get("eval_contract_id") or "").strip()
    study_id = _substitute_vars_text(raw_study_id, base_vars, strict_vars=used_templates_or_vars, context_label="study_id")
    contract_id = _substitute_vars_text(
        raw_contract_id, {**base_vars, "study_id": study_id},
        strict_vars=used_templates_or_vars, context_label="eval_contract_id",
    )
    if not study_id or not contract_id:
        raise ValueError("Recipe requires study_id and eval_contract_id")

    raw_snap_inc: list[str] = []
    for inc_src in (resolved_map.get("snapshot_include"), common.get("snapshot_include")):
        if inc_src is not None:
            if isinstance(inc_src, str) or not isinstance(inc_src, Sequence):
                raise ValueError("snapshot_include must be a list of workspace-relative paths")
            for raw_p in inc_src:
                if not isinstance(raw_p, str) or not raw_p.strip():
                    raise ValueError("snapshot_include entries must be non-empty strings")
                rel_p = relative_path(
                    _substitute_vars_text(
                        raw_p.strip(), {**base_vars, "study_id": study_id},
                        strict_vars=used_templates_or_vars, context_label="snapshot_include",
                    )
                )
                if any(part.lower() in {".git", ".looplab"} for part in rel_p.parts):
                    raise ValueError(f"snapshot_include cannot reference .git or .looplab: {raw_p!r}")
                raw_snap_inc.append(rel_p.as_posix())
    snapshot_include = tuple(dict.fromkeys(raw_snap_inc))

    raw_arms = resolved_map.get("arms")
    if not isinstance(raw_arms, Sequence) or isinstance(raw_arms, (str, bytes)) or not raw_arms:
        raise ValueError("Recipe requires a nonempty arms list")
    common_argv = tuple(common.get("argv", ()))
    common_env = dict(common.get("env", {}))
    common_stages_raw = common.get("stages")
    common_stages: tuple[Mapping[str, Any], ...] = ()
    if common_stages_raw is not None:
        if not isinstance(common_stages_raw, Sequence) or isinstance(common_stages_raw, (str, bytes)):
            raise ValueError("recipe.common.stages must be a list of stage mappings")
        common_stages = tuple(common_stages_raw)
    common_extra_raw = common.get("extra_stages")
    if common_extra_raw is not None:
        if not isinstance(common_extra_raw, Sequence) or isinstance(common_extra_raw, (str, bytes)):
            raise ValueError("recipe.common.extra_stages must be a list of stage mappings")
        common_stages = _merge_extra_stages(common_stages, tuple(common_extra_raw))
    common_stage_overrides = common.get("stage_overrides")
    if common_stage_overrides is not None and not isinstance(common_stage_overrides, Mapping):
        raise ValueError("recipe.common.stage_overrides must be a mapping")
    common_argv_append = tuple(str(x) for x in (common.get("argv_append") or ()))
    common_argv_remove = tuple(str(x) for x in (common.get("argv_remove") or ()))

    default_wave = resolved_map.get("wave_id", common.get("wave_id"))
    default_priority = parse_priority(resolved_map.get("priority", common.get("priority", 0)))
    default_parked = bool(resolved_map.get("start_parked", common.get("start_parked", False)))

    arms: list[ArmSpec] = []
    for idx, item in enumerate(raw_arms):
        if not isinstance(item, Mapping):
            raise ValueError("Each arm entry must be a mapping")
        arm_id = str(item.get("arm_id") or item.get("arm") or "").strip()
        if arm_unknown := sorted(set(item) - _ARM_KEYS):
            if strict:
                raise ValueError(f"Unknown keys in arm {arm_id or idx!r}: {arm_unknown}")
            ignored.extend(f"arms[{arm_id or idx}].{k}" for k in arm_unknown)
        arm_vars = {**base_vars, **_coerce_vars_map(item.get("vars"))}
        arm_strict_vars = used_templates_or_vars or ("vars" in item)
        arm_stages_raw = item.get("stages")
        if arm_stages_raw is not None:
            if not isinstance(arm_stages_raw, Sequence) or isinstance(arm_stages_raw, (str, bytes)):
                raise ValueError(f"Arm {arm_id!r} stages must be a list")
            arm_stages = tuple(arm_stages_raw)
        else:
            arm_stages = common_stages
        arm_extra_raw = item.get("extra_stages")
        if arm_extra_raw is not None:
            if not isinstance(arm_extra_raw, Sequence) or isinstance(arm_extra_raw, (str, bytes)):
                raise ValueError(f"Arm {arm_id!r} extra_stages must be a list")
            arm_stages = _merge_extra_stages(arm_stages, tuple(arm_extra_raw))
        merged_stage_overrides = _merge_stage_override_maps(common_stage_overrides, item.get("stage_overrides"))
        raw_arm_append = item.get("argv_append", ())
        if isinstance(raw_arm_append, str) or not isinstance(raw_arm_append, Sequence):
            raise ValueError(f"Arm {arm_id!r} argv_append must be a list")
        raw_arm_remove = item.get("argv_remove", ())
        if isinstance(raw_arm_remove, str) or not isinstance(raw_arm_remove, Sequence):
            raise ValueError(f"Arm {arm_id!r} argv_remove must be a list")
        argv = tuple(item.get("argv", common_argv))
        raw_indices = item.get("gpu_indices", item.get("gpus", ()))
        indices = _parse_gpu_indices(raw_indices)
        accelerators = int(
            item.get(
                "accelerators",
                item["gpus"] if isinstance(item.get("gpus"), int) else common.get("accelerators", 0),
            )
        )
        priority = parse_priority(item.get("priority", default_priority))
        arms.append(ArmSpec(
            arm_id=arm_id,
            argv=argv,
            overrides=dict(item.get("overrides", {})),
            stage_overrides=merged_stage_overrides,
            env={**common_env, **dict(item.get("env", {}))},
            accelerators=accelerators,
            topology=item.get("topology", common.get("topology")),
            vendor=item.get("vendor", common.get("vendor")),
            model=item.get("model", common.get("model")),
            cpu_cores=int(item.get("cpu_cores", common.get("cpu_cores", 1))),
            ram_mib=int(item.get("ram_mib", common.get("ram_mib", 0))),
            gpu_indices=indices,
            quiet_host=bool(item.get("quiet_host", common.get("quiet_host", False))),
            timeout_s=float(item.get("timeout_s", common.get("timeout_s", 3600.0))),
            preflight_argv=tuple(item.get("preflight_argv", common.get("preflight_argv", ()))),
            eval_argv=tuple(item.get("eval_argv", common.get("eval_argv", ()))),
            benchmark_argv=tuple(item.get("benchmark_argv", common.get("benchmark_argv", ()))),
            parent_attempt_ids=tuple(item.get("parent_attempt_ids", common.get("parent_attempt_ids", ()))),
            control_exp_id=item.get("control_exp_id", common.get("control_exp_id")),
            hypothesis_id=item.get("hypothesis_id"),
            stages=arm_stages,
            wave_id=item.get("wave_id", default_wave),
            priority=priority,
            start_parked=bool(item.get("start_parked", default_parked)),
            reuse_stages=dict(item.get("reuse_stages", {})),
            intervention=str(item.get("intervention", "")),
            contrast=item.get("contrast", common.get("contrast")),
            scope_key=item.get("scope_key", common.get("scope_key")),
            vars=arm_vars,
            strict_vars=arm_strict_vars,
            argv_append=(*common_argv_append, *(str(x) for x in raw_arm_append)),
            argv_remove=(*common_argv_remove, *(str(x) for x in raw_arm_remove)),
            host_id=item.get("host_id", common.get("host_id")),
            host_affinity=item.get("host_affinity", common.get("host_affinity")),
            node_reservation_mode=item.get(
                "node_reservation_mode",
                item.get(
                    "quiet_host_mode",
                    common.get("node_reservation_mode", common.get("quiet_host_mode")),
                ),
            ),
        ))
    return MultiArmRecipe(
        study_id=study_id,
        eval_contract_id=contract_id,
        arms=tuple(arms),
        schema_version=raw_schema,
        ignored_keys=tuple(dict.fromkeys(ignored)),
        snapshot_include=snapshot_include,
    )


def _estimate_arm_device_hours(arm: ArmSpec, stages: tuple[d.StageSpec, ...]) -> float:
    return sum(
        s.resources.accelerator_count * (s.timeout_s or 0.0)
        for s in stages
        if s.stage_id not in arm.reuse_stages
    ) / 3600.0


def _compute_arm_diffs(
    arms: Sequence[ArmSpec], stage_plans: Mapping[str, tuple[d.StageSpec, ...]],
) -> dict[str, dict[str, Any]]:
    if not arms:
        return {}
    ref_arm = arms[0]
    ref_stages = {s.stage_id: s for s in stage_plans[ref_arm.arm_id]}
    diffs: dict[str, dict[str, Any]] = {}
    for arm in arms:
        cur_stages = {s.stage_id: s for s in stage_plans[arm.arm_id]}
        arm_diff: dict[str, Any] = {}
        for sid, spec in cur_stages.items():
            base_spec = ref_stages.get(sid)
            if base_spec is None:
                arm_diff[sid] = {"status": "added_stage", "argv": list(spec.argv)}
                continue
            if spec.argv != base_spec.argv or spec.env != base_spec.env or spec.resources != base_spec.resources:
                entry: dict[str, Any] = {}
                if spec.argv != base_spec.argv:
                    entry["argv"] = list(spec.argv)
                    if spec.argv_overrides:
                        entry["argv_overrides"] = dict(spec.argv_overrides)
                    entry["added_tokens"] = [t for t in spec.argv if t not in base_spec.argv]
                    entry["removed_tokens"] = [t for t in base_spec.argv if t not in spec.argv]
                if spec.env != base_spec.env:
                    entry["env_diff"] = {
                        k: v for k, v in spec.env.items() if base_spec.env.get(k) != v
                    }
                if spec.resources != base_spec.resources:
                    entry["accelerators"] = spec.resources.accelerator_count
                arm_diff[sid] = entry
        for sid in ref_stages:
            if sid not in cur_stages:
                arm_diff[sid] = {"status": "removed_stage"}
        diffs[arm.arm_id] = arm_diff
    return diffs


def filter_recipe_arms(
    parsed: MultiArmRecipe, only_arms: Sequence[str] | None,
) -> MultiArmRecipe:
    """Filter a parsed MultiArmRecipe down to explicitly requested arm_id(s) (--only-arm)."""
    if not only_arms:
        return parsed
    wanted: list[str] = []
    for raw in only_arms:
        for tok in str(raw).split(","):
            clean = tok.strip()
            if clean and clean not in wanted:
                wanted.append(clean)
    if not wanted:
        return parsed
    available = [arm.arm_id for arm in parsed.arms]
    unknown = [w for w in wanted if w not in set(available)]
    if unknown:
        raise ValueError(
            f"Unknown --only-arm {unknown[0]!r}; available arms in recipe: {available}"
        )
    wanted_set = set(wanted)
    selected = tuple(arm for arm in parsed.arms if arm.arm_id in wanted_set)
    return MultiArmRecipe(
        study_id=parsed.study_id,
        eval_contract_id=parsed.eval_contract_id,
        arms=selected,
        schema_version=parsed.schema_version,
        ignored_keys=parsed.ignored_keys,
        snapshot_include=parsed.snapshot_include,
    )


_OUT_FLAG_LINT_RE = re.compile(
    r"--(?:[a-z0-9_-]*?(?:out|output|save|dest|report)[a-z0-9_-]*)\Z",
    re.IGNORECASE,
)
_INPUT_FLAG_PREFIXES = (
    "--in", "--ref", "--anchor", "--base", "--from", "--ctrl", "--control", "--ckpt", "--checkpoint", "--data",
)
_MANAGED_OUT_MARKERS = (
    "$LOOPLAB_OUT_DIR",
    "${LOOPLAB_OUT_DIR}",
    "{looplab_out_dir}",
    "$LOOPLAB_STAGE_DIR",
    "${LOOPLAB_STAGE_DIR}",
    "{looplab_stage_dir}",
    "$LOOPLAB_RUN_DIR",
    "${LOOPLAB_RUN_DIR}",
    "{looplab_run_dir}",
)


def lint_stage_output_path_mismatches(stages: Sequence[d.StageSpec]) -> list[dict[str, str]]:
    """Detect declared relative StageSpec.outputs paired with external absolute output paths in argv."""
    findings: list[dict[str, str]] = []
    for spec in stages:
        if not spec.outputs or not spec.argv:
            continue
        argv_text = " ".join(str(t) for t in spec.argv)
        uses_managed_out = any(marker in argv_text for marker in _MANAGED_OUT_MARKERS)
        out_by_basename = {Path(str(rel)).name: (str(k), str(rel)) for k, rel in spec.outputs.items()}
        first_out_key, first_out_rel = next(iter((str(k), str(v)) for k, v in spec.outputs.items()))
        seen_pairs: set[tuple[str, str]] = set()
        for idx, raw_tok in enumerate(spec.argv):
            tok = str(raw_tok)
            prev_flag = str(spec.argv[idx - 1]) if idx > 0 else ""
            flag_part, sep, val_part = tok.partition("=")
            path_val = val_part if (sep and flag_part.startswith("--")) else (tok if not tok.startswith("--") else "")
            flag_name = flag_part if sep else (prev_flag if prev_flag.startswith("--") else "")
            if not path_val.startswith("/") or any(marker in path_val for marker in _MANAGED_OUT_MARKERS):
                continue
            if flag_name.lower().startswith(_INPUT_FLAG_PREFIXES):
                continue
            base_name = Path(path_val).name
            matched = out_by_basename.get(base_name)
            is_out_flag = bool(flag_name and _OUT_FLAG_LINT_RE.match(flag_name))
            if matched is None and not (is_out_flag and not uses_managed_out):
                continue
            out_key, rel_out = matched if matched is not None else (first_out_key, first_out_rel)
            if (out_key, path_val) in seen_pairs:
                continue
            seen_pairs.add((out_key, path_val))
            findings.append({
                "code": "OUTPUT_PATH_MISMATCH",
                "stage_id": spec.stage_id,
                "output": out_key,
                "declared_rel_path": rel_out,
                "argv_flag": flag_name,
                "argv_path": path_val,
                "message": (
                    f"OUTPUT_PATH_MISMATCH: stage {spec.stage_id!r} declares relative output "
                    f"{out_key!r}={rel_out!r} (settled from $LOOPLAB_OUT_DIR) while argv passes "
                    f"external path {path_val!r}"
                ),
                "hint": (
                    f"Pass '{{looplab_out_dir}}/{rel_out}' in argv and use "
                    f"durable_publish: {{{out_key!r}: {path_val!r}}} if an external durable copy is needed."
                ),
            })
    return findings


def preview_multi_arm(
    recipe: MultiArmRecipe | Mapping[str, Any],
    *,
    workspace: Path | None = None,
    client: LoopLabClient | None = None,
    allow_gpu_indices: bool = False,
    forbid_dirty_git: bool = False,
    only_arms: Sequence[str] | None = None,
    strict_output_paths: bool = False,
) -> dict[str, Any]:
    """Validate a multi-arm recipe without writing to authority or reserving devices."""
    resolved_workspace = Path(workspace).resolve(strict=True) if workspace is not None else None
    parsed = filter_recipe_arms(_coerce_recipe(recipe, workspace=resolved_workspace), only_arms)
    stage_plans = plan_multi_arm(parsed, workspace=resolved_workspace)
    warnings: list[str] = []
    errors: list[dict[str, Any]] = []
    if parsed.ignored_keys:
        warnings.append(
            f"Ignored unknown keys in legacy recipe: {', '.join(parsed.ignored_keys)} "
            f"(set schema_version: {RECIPE_SCHEMA_V23!r} for strict validation)"
        )

    effective_includes: tuple[str, ...] = parsed.snapshot_include
    if resolved_workspace is not None:
        if forbid_dirty_git:
            try:
                checked_git_provenance(resolved_workspace, forbid_dirty_git=True)
            except Exception as exc:  # noqa: BLE001 — preview reports all admission blockers
                errors.append({"code": "DIRTY_GIT", "message": str(exc)})
        try:
            effective_includes = _load_workspace_snapshot_includes(resolved_workspace, parsed.snapshot_include)
        except Exception as exc:  # noqa: BLE001
            errors.append({"code": "INVALID_SNAPSHOT_INCLUDE", "path": ".looplab/snapshot.yaml", "message": str(exc)})
        for inc_path in effective_includes:
            try:
                target_inc = contained_path(resolved_workspace, inc_path)
                if not target_inc.exists() or target_inc.is_symlink():
                    errors.append({
                        "code": "MISSING_SNAPSHOT_INCLUDE",
                        "path": inc_path,
                        "message": f"snapshot_include path {inc_path!r} is missing or a symbolic link",
                    })
            except Exception as exc:  # noqa: BLE001
                errors.append({"code": "INVALID_SNAPSHOT_INCLUDE", "path": inc_path, "message": str(exc)})

    stages_by_arm: dict[str, list[dict[str, Any]]] = {}
    output_path_mismatches: list[dict[str, str]] = []
    total_device_hours = 0.0
    max_accelerators = 0
    shared_resolve_cache: dict[str, Path] = {}
    used_contract_ids: set[str] = {parsed.eval_contract_id} if parsed.eval_contract_id else set()
    pinned_hosts: list[tuple[str, str, str]] = []
    unpinned_dependent_stages: list[tuple[str, str, list[str]]] = []
    has_score_stage = False
    for arm in parsed.arms:
        stages = stage_plans[arm.arm_id]
        total_device_hours += _estimate_arm_device_hours(arm, stages)
        if resolved_workspace is not None:
            for finding in lint_stage_argv_paths(stages, resolved_workspace, resolve_cache=shared_resolve_cache):
                errors.append({"code": "SNAPSHOT_ABSOLUTE_PATH", "arm_id": arm.arm_id, **finding})
        for out_mismatch in lint_stage_output_path_mismatches(stages):
            entry = {"arm_id": arm.arm_id, **out_mismatch}
            output_path_mismatches.append(entry)
            warnings.append(f"Arm {arm.arm_id!r}: {out_mismatch['message']} ({out_mismatch['hint']})")
            if strict_output_paths:
                errors.append(entry)
        stage_summaries: list[dict[str, Any]] = []
        for spec in stages:
            if spec.role == "score":
                has_score_stage = True
            if isinstance(spec.evaluator_ref, str) and spec.evaluator_ref.startswith("contract:"):
                used_contract_ids.add(spec.evaluator_ref.removeprefix("contract:"))
            if spec.resources.host_id:
                pinned_hosts.append((arm.arm_id, spec.stage_id, spec.resources.host_id))
            elif spec.needs and spec.resources.host_affinity in {None, "any"}:
                unpinned_dependent_stages.append((arm.arm_id, spec.stage_id, list(spec.needs)))
            if spec.role == "benchmark" and not spec.optional:
                warnings.append(
                    f"Arm {arm.arm_id!r} benchmark stage {spec.stage_id!r} has optional=False; "
                    "a benchmark failure will mark the entire attempt FAILED even after VALID_OBSERVED scoring "
                    "(consider setting optional: true)."
                )
            for pub_key, pub_val in spec.durable_publish.items():
                pub_targets = (pub_val,) if isinstance(pub_val, str) else tuple(pub_val)
                ephemeral = [pt for pt in pub_targets if str(pt).startswith(("/tmp/", "/var/tmp/", "/dev/shm/"))]
                if ephemeral:
                    warnings.append(
                        f"Arm {arm.arm_id!r} stage {spec.stage_id!r} durable_publish[{pub_key!r}] targets ephemeral "
                        f"path(s) {ephemeral}; include a persistent storage path to survive restarts."
                    )
            if spec.resources.accelerator_count > max_accelerators:
                max_accelerators = spec.resources.accelerator_count
            if spec.resources.gpu_indices and not allow_gpu_indices:
                warnings.append(
                    f"Arm {arm.arm_id!r} stage {spec.stage_id!r} pins hardcoded gpu_indices="
                    f"{list(spec.resources.gpu_indices)}; omit gpu_indices to let the gang allocator "
                    "assign free devices dynamically, or pass --allow-gpu-indices."
                )
            stage_summaries.append({
                "stage_id": spec.stage_id,
                "role": spec.role,
                "needs": list(spec.needs),
                "reused": spec.stage_id in arm.reuse_stages,
                "optional": spec.optional,
                "priority_boost": spec.priority_boost,
                "accelerators": spec.resources.accelerator_count,
                "cpu_cores": spec.resources.cpu_cores,
                "ram_mib": spec.resources.ram_mib,
                "timeout_s": spec.timeout_s,
                "evaluator_ref": spec.evaluator_ref,
                "argv": list(spec.argv),
            })
        stages_by_arm[arm.arm_id] = stage_summaries

    workspace_eval_shas: dict[str, str] = {}
    if resolved_workspace is not None and (resolved_workspace / ".looplab" / "evaluators.yaml").is_file():
        from looplab.runtime.project_config import load_project_evaluators

        try:
            for ev_item in load_project_evaluators(resolved_workspace):
                workspace_eval_shas[ev_item.contract.eval_contract_id] = ev_item.contract.closure_sha256
        except Exception as ev_exc:  # noqa: BLE001
            if has_score_stage or any(cid in str(ev_exc) for cid in used_contract_ids):
                errors.append({
                    "code": "CLOSURE_SHA256_DRIFT",
                    "message": str(ev_exc),
                    "hint": "Update closure_sha256 in .looplab/evaluators.yaml (or set closure_sha256: auto).",
                })

    budget_check: dict[str, Any] | None = None
    if client is not None:
        from contextlib import suppress
        from looplab.clients.cli import _study_context

        try:
            full_snap, study, revision = _study_context(client, parsed.study_id)
            if study.get("state") != "OPEN":
                errors.append({
                    "code": "STUDY_NOT_OPEN",
                    "message": f"Study {parsed.study_id!r} is in state {study.get('state')!r}, not OPEN",
                })
            rev_contracts_map = {
                str(row["eval_contract_id"]): str(row.get("closure_sha256") or "")
                for row in revision.get("eval_contracts", ())
                if isinstance(row, Mapping) and row.get("eval_contract_id")
            }
            contracts = set(rev_contracts_map)
            for req_cid in sorted(used_contract_ids):
                if req_cid not in contracts:
                    errors.append({
                        "code": "UNKNOWN_CONTRACT",
                        "eval_contract_id": req_cid,
                        "message": (
                            f"eval_contract_id {req_cid!r} is not active in study {parsed.study_id!r}. "
                            f"Active contracts: {sorted(contracts)}"
                        ),
                        "hint": f"ll amend {parsed.study_id} --add-contract {req_cid}",
                    })
                elif req_cid in workspace_eval_shas:
                    rev_sha = rev_contracts_map[req_cid]
                    ws_sha = workspace_eval_shas[req_cid]
                    if rev_sha and ws_sha and rev_sha != ws_sha:
                        errors.append({
                            "code": "CLOSURE_SHA256_DRIFT",
                            "eval_contract_id": req_cid,
                            "revision_sha256": rev_sha,
                            "workspace_sha256": ws_sha,
                            "message": (
                                f"Evaluator {req_cid!r} closure_sha256 in study {parsed.study_id!r} "
                                f"({rev_sha[:12]}) differs from workspace .looplab/evaluators.yaml ({ws_sha[:12]})"
                            ),
                            "hint": f"ll amend {parsed.study_id} --add-contract {req_cid}",
                        })

            known_hosts: dict[str, dict[str, Any]] = {}
            if getattr(client, "_service", None) is not None:
                comp_backend = client._service.compute
                loc_on = bool(getattr(comp_backend, "local_enabled", comp_backend is not None))
                loc_press: dict[str, Any] = {}
                loc_disk_fn = getattr(comp_backend, "local_disk_health", None)
                if loc_on and callable(loc_disk_fn):
                    with suppress(Exception):
                        loc_press = dict(loc_disk_fn())
                known_hosts["local"] = {
                    "status": "online" if loc_on else "disabled",
                    "pressure": loc_press,
                }
                list_w_fn = (
                    getattr(comp_backend, "list_workers_cached", None)
                    or getattr(comp_backend, "list_workers", None)
                )
                if callable(list_w_fn):
                    with suppress(Exception):
                        for w_info in list_w_fn():
                            if isinstance(w_info, Mapping) and w_info.get("host_id"):
                                known_hosts[str(w_info["host_id"])] = {
                                    "status": str(w_info.get("status") or "unknown"),
                                    "pressure": (
                                        dict(w_info["pressure"])
                                        if isinstance(w_info.get("pressure"), Mapping)
                                        else {}
                                    ),
                                }
            elif client.http is not None:
                with suppress(Exception):
                    w_rep = client.http.request("GET", "/api/workers?refresh=false")
                    if w_rep.status < 400 and isinstance(w_rep.body, Mapping):
                        loc_on = bool(w_rep.body.get("local_enabled", True))
                        known_hosts["local"] = {"status": "online" if loc_on else "disabled", "pressure": {}}
                        for w_info in w_rep.body.get("workers") or ():
                            if isinstance(w_info, Mapping) and w_info.get("host_id"):
                                known_hosts[str(w_info["host_id"])] = {
                                    "status": str(w_info.get("status") or "unknown"),
                                    "pressure": (
                                        dict(w_info["pressure"])
                                        if isinstance(w_info.get("pressure"), Mapping)
                                        else {}
                                    ),
                                }
                    else:
                        t_rep = client.http.request("GET", "/api/telemetry")
                        if t_rep.status < 400 and isinstance(t_rep.body, Mapping) and isinstance(
                            t_rep.body.get("hosts"), Mapping
                        ):
                            for hk, hv in t_rep.body["hosts"].items():
                                if isinstance(hv, Mapping):
                                    known_hosts[str(hk)] = {
                                        "status": str(hv.get("status") or "unknown"),
                                        "pressure": (
                                            dict(hv["pressure"])
                                            if isinstance(hv.get("pressure"), Mapping)
                                            else {}
                                        ),
                                    }

            if known_hosts:
                online_hosts = [hk for hk, hv in known_hosts.items() if hv.get("status") == "online"]
                for p_arm, p_stg, p_host in pinned_hosts:
                    h_info = known_hosts.get(p_host)
                    if h_info is None or h_info.get("status") != "online":
                        h_state = "unregistered" if h_info is None else str(h_info.get("status"))
                        errors.append({
                            "code": "UNKNOWN_OR_OFFLINE_HOST",
                            "arm_id": p_arm,
                            "stage_id": p_stg,
                            "host_id": p_host,
                            "message": (
                                f"Arm {p_arm!r} stage {p_stg!r} pins host_id={p_host!r} ({h_state}); "
                                f"online hosts: {sorted(online_hosts)}"
                            ),
                        })
                warned_press_hosts: set[str] = set()
                candidate_hosts = {p_host for _, _, p_host in pinned_hosts} or set(online_hosts)
                for ch in sorted(candidate_hosts):
                    h_press = (known_hosts.get(ch) or {}).get("pressure") or {}
                    if (
                        isinstance(h_press, Mapping)
                        and (h_press.get("disk_pressure") is True or h_press.get("admitting") is False)
                        and ch not in warned_press_hosts
                    ):
                        warned_press_hosts.add(ch)
                        warnings.append(
                            f"Host {ch!r} currently reports disk_pressure (admitting=False; "
                            f"reasons={h_press.get('reasons', [])}); free disk space before new stages can start."
                        )
                if len(online_hosts) >= 2 and unpinned_dependent_stages:
                    first_arm, first_stg, first_needs = unpinned_dependent_stages[0]
                    warnings.append(
                        f"Multi-host pool ({sorted(online_hosts)}) detected while dependent stage "
                        f"{first_arm!r}:{first_stg!r} (needs={first_needs}) lacks host_id or "
                        "host_affinity ('same_host' or 'stage:<producer>'); set host_affinity: same_host "
                        "if downstream stages read local files outside CAS."
                    )
            terminal_attempts = {"SUCCEEDED", "REUSED", "FAILED", "CANCELLED", "SUPERSEDED", "CRASHED"}
            study_attempts = [
                row for row in full_snap.get("attempts", ())
                if isinstance(row, Mapping) and row.get("study_id") == parsed.study_id
            ]
            live_attempts = [
                row for row in study_attempts
                if row.get("pending_cost_invocations") or row.get("state") not in terminal_attempts
            ]
            spent = (
                sum(float(row.get("device_hours_spent", 0.0) or 0.0) for row in study_attempts)
                if study_attempts else float(study.get("device_hours_spent", 0.0) or 0.0)
            )
            reserved = sum(
                max(
                    0.0,
                    float(row.get("estimated_device_hours", 0.0) or 0.0)
                    - float(row.get("device_hours_spent", 0.0) or 0.0),
                )
                for row in live_attempts
            )
            cap = revision.get("budget", {}).get("device_hours_cap")
            budget_check = {
                "device_hours_cap": float(cap) if cap is not None else None,
                "spent": round(spent, 4),
                "reserved": round(reserved, 4),
                "requested": round(total_device_hours, 4),
                "remaining_after": (
                    round(float(cap) - (spent + reserved + total_device_hours), 4)
                    if cap is not None else None
                ),
            }
            if cap is not None:
                cap_f = float(cap)
                needed = spent + reserved + total_device_hours
                if needed > cap_f:
                    errors.append({
                        "code": "BUDGET_EXCEEDED",
                        "guard_id": "device_hours_cap",
                        "message": (
                            f"Estimated device hours ({total_device_hours:.2f}h) plus spent ({spent:.2f}h) "
                            f"and live reserved ({reserved:.2f}h) = {needed:.2f}h exceeds study cap ({cap_f:.2f}h)"
                        ),
                        "hint": (
                            f"ll amend {parsed.study_id} --device-hours-cap {round(needed + 4.0, 2)} "
                            "--reason 'Raise budget cap for wave/retry'"
                        ),
                    })
                elif cap_f > 0 and (cap_f - needed) < 0.10 * cap_f and total_device_hours > 0:
                    warnings.append(
                        f"Tight device_hours_cap headroom ({cap_f - needed:.2f}h remaining out of {cap_f:.2f}h); "
                        f"retrying one arm while siblings run may require 'll amend {parsed.study_id} --device-hours-cap <H>'."
                    )
            if max_accelerators >= 2 and int(revision.get("prefetch_depth", 0) or 0) == 0:
                warnings.append(
                    f"Study {parsed.study_id!r} has prefetch_depth=0 for a multi-accelerator ({max_accelerators}x) recipe; "
                    f"consider 'll amend {parsed.study_id} --prefetch-depth 2 --reason \"Enable prefetch buffer\"'."
                )
        except Exception as exc:  # noqa: BLE001 — preview reports unreachable/missing study cleanly
            errors.append({"code": "STUDY_UNAVAILABLE", "message": str(exc)})

    ready = not errors
    hint = (
        "Recipe is valid; remove --preview to submit selected arms."
        if ready
        else "Resolve the errors above before submitting (check absolute paths, contracts, or budget)."
    )
    out_preview: dict[str, Any] = {
        "preview": True,
        "ready": ready,
        "schema_version": parsed.schema_version or "legacy",
        "study_id": parsed.study_id,
        "eval_contract_id": parsed.eval_contract_id,
        "arms": [arm.arm_id for arm in parsed.arms],
        "stages_by_arm": stages_by_arm,
        "arm_diffs": _compute_arm_diffs(parsed.arms, stage_plans),
        "snapshot_include": list(effective_includes),
        "estimated_device_hours": round(total_device_hours, 4),
        "warnings": warnings,
        "output_path_mismatches": output_path_mismatches,
        "ignored_keys": list(parsed.ignored_keys),
        "errors": errors,
        "next_action": "submit" if ready else "fix_errors",
        "hint": hint,
    }
    if budget_check is not None:
        out_preview["budget_check"] = budget_check
    return out_preview


def submit_multi_arm(
    client: LoopLabClient,
    recipe: MultiArmRecipe | Mapping[str, Any],
    *,
    workspace: Path,
    forbid_dirty_git: bool = False,
    submission_id: str | None = None,
    strict_snapshot_paths: bool | None = None,
    allow_gpu_indices: bool = False,
    priority_override: int | None = None,
    only_arms: Sequence[str] | None = None,
) -> dict[str, Reply]:
    """Snapshot workspace once and submit all planned arms sequentially with per-arm idempotency keys.

    Safe to retry after partial failures or dropped responses: supplying the same ``submission_id``
    (or omitting it for an identical study/protocol/contract/source/recipe) reuses deterministic
    attempt and idempotency keys so already-accepted arms are never duplicated.
    """
    from looplab.clients.cli import _fences, _source_reference, _study_context

    if submission_id is not None and (not isinstance(submission_id, str) or not submission_id.strip()):
        raise ValueError("submission_id must be a non-empty string when provided")
    resolved_ws = Path(workspace).resolve(strict=True)
    parsed = filter_recipe_arms(_coerce_recipe(recipe, workspace=resolved_ws), only_arms)
    stage_plans = plan_multi_arm(parsed, workspace=resolved_ws)
    enforce_lint = (
        strict_snapshot_paths
        if strict_snapshot_paths is not None
        else not isinstance(recipe, MultiArmRecipe)
    )
    if enforce_lint:
        shared_resolve_cache: dict[str, Path] = {}
        for arm in parsed.arms:
            findings = lint_stage_argv_paths(
                stage_plans[arm.arm_id], resolved_ws, resolve_cache=shared_resolve_cache,
            )
            if findings:
                first = findings[0]
                raise ValueError(
                    f"Arm {arm.arm_id!r} stage {first['stage_id']!r}: {first['reason']} ({first['hint']})"
                )
    del allow_gpu_indices

    snapshot, study, _ = _study_context(client, parsed.study_id)
    source, provenance, skills = _source_reference(
        resolved_ws,
        snapshot["namespace_id"],
        forbid_dirty_git=forbid_dirty_git,
        snapshot_include=parsed.snapshot_include or None,
        client=client,
    )
    if submission_id is not None:
        batch_key = d.content_digest(("multi-arm", parsed.study_id, submission_id.strip()))[:16]
    else:
        batch_key = d.content_digest((
            "multi-arm",
            parsed.study_id,
            study["protocol_rev"],
            parsed.eval_contract_id,
            source.sha256,
            tuple(
                (
                    arm.arm_id,
                    stage_plans[arm.arm_id],
                    arm.parent_attempt_ids,
                    arm.control_exp_id,
                    arm.hypothesis_id,
                    arm.reuse_stages,
                )
                for arm in parsed.arms
            ),
        ))[:16]
    replies: dict[str, Reply] = {}
    for arm in parsed.arms:
        stages = stage_plans[arm.arm_id]
        arm_hash = d.content_digest((batch_key, arm.arm_id))[:12]
        attempt_id = f"{arm.arm_id}-{arm_hash}"
        idempotency_key = f"multi-arm:{batch_key}:{arm.arm_id}"
        est_hours = _estimate_arm_device_hours(arm, stages)
        priority = priority_override if priority_override is not None else arm.priority
        payload: dict[str, Any] = {
            "eval_contract_id": parsed.eval_contract_id,
            "source_digest": source.sha256,
            "source_ref": source,
            "git_provenance": provenance,
            "project_skill_index": skills,
            "applied_config_digest": d.content_digest(stages),
            "stages": stages,
            "experiment_id": attempt_id,
            "attempt_id": attempt_id,
            "arm_name": arm.arm_id,
        }
        if arm.parent_attempt_ids:
            payload["parent_attempt_ids"] = list(arm.parent_attempt_ids)
        if arm.control_exp_id:
            payload["control_exp_id"] = arm.control_exp_id
        if arm.hypothesis_id:
            payload["hypothesis_id"] = arm.hypothesis_id
        if arm.wave_id:
            payload["wave_id"] = arm.wave_id
        if priority:
            payload["priority"] = priority
        if arm.start_parked:
            payload["start_parked"] = True
        if arm.reuse_stages:
            payload["reuse_stages"] = dict(arm.reuse_stages)
        if arm.intervention:
            payload["intervention"] = arm.intervention
        if arm.contrast:
            payload["contrast"] = arm.contrast
        if arm.scope_key:
            payload["scope_key"] = arm.scope_key
        if est_hours > 0:
            payload["estimated_device_hours"] = est_hours
        request = {
            **_fences(study),
            "study_id": parsed.study_id,
            "kind": "experiment",
            "idempotency_key": idempotency_key,
            "payload": payload,
        }
        try:
            replies[arm.arm_id] = client.invoke("submit", request)
        except Exception as exc:
            accepted = ", ".join(replies) if replies else "none"
            raise RuntimeError(
                f"submit_multi_arm interrupted at arm {arm.arm_id!r} "
                f"(already accepted: {accepted}); retry with the same submission_id to resume safely"
            ) from exc
    return replies


__all__ = [
    "ArmSpec",
    "MultiArmRecipe",
    "RECIPE_SCHEMA_V23",
    "RECIPE_SCHEMA_V25",
    "build_arm_resources",
    "filter_recipe_arms",
    "lint_stage_output_path_mismatches",
    "load_recipe_file",
    "override_argv_flags",
    "parse_priority",
    "plan_multi_arm",
    "preview_multi_arm",
    "submit_multi_arm",
]
