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

from looplab.clients.sdk import LoopLabClient, Reply
from looplab.core.state_machine import stage_order
from looplab.protocol import dto as d
from looplab.runtime.workspace import checked_git_provenance, lint_stage_argv_paths, secure_regular

RECIPE_SCHEMA_V23 = "looplab.recipe/v2.3"
_MAX_RECIPE_BYTES = 512 * 1024
_ARM_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")
_RESERVED_FLAGS = frozenset({
    "--eval-contract-id", "--gpu-indices", "--cuda-visible-devices",
    "--master-port", "--master-addr", "--rdzv-endpoint",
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
})
_COMMON_KEYS = frozenset({
    "study_id", "eval_contract_id", "argv", "env", "accelerators", "gpus", "topology",
    "vendor", "model", "cpu_cores", "ram_mib", "gpu_indices", "quiet_host", "timeout_s",
    "preflight_argv", "eval_argv", "benchmark_argv", "parent_attempt_ids", "control_exp_id",
    "stages", "wave_id", "priority", "start_parked", "scope_key", "contrast",
})
_ARM_KEYS = frozenset({
    "arm_id", "arm", "argv", "overrides", "stage_overrides", "env", "accelerators", "gpus",
    "topology", "vendor", "model", "cpu_cores", "ram_mib", "gpu_indices", "quiet_host",
    "timeout_s", "preflight_argv", "eval_argv", "benchmark_argv", "parent_attempt_ids",
    "control_exp_id", "hypothesis_id", "stages", "wave_id", "priority", "start_parked",
    "reuse_stages", "intervention", "contrast", "scope_key", "description",
})
_STAGE_KEYS = frozenset({
    "id", "stage_id", "role", "argv", "needs", "inputs", "outputs", "resources",
    "timeout_s", "priority_boost", "optional", "cache", "cwd", "env",
    "evaluator_ref", "checkpoint", "argv_overrides", "overrides",
})
_RESOURCE_KEYS = frozenset({
    "cpu_cores", "cpus", "ram_mib", "accelerators", "accelerator_count",
    "gpus", "topology", "vendor", "accelerator_vendor", "model", "accelerator_model",
    "gpu_indices", "quiet_host", "reserve_node", "exclusive", "gang",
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


def load_recipe_file(path: Path) -> dict[str, Any]:
    """Load a YAML or JSON multi-arm recipe safely via secure_regular."""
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


def override_argv_flags(
    argv: Sequence[str], changes: Mapping[str, str | int | float] | None,
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Safely patch long CLI flags on a structured argv vector without shell interpolation."""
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
            not isinstance(flag, str) or not re.fullmatch(r"--[a-zA-Z][a-zA-Z0-9_-]{0,95}", flag)
            or flag.replace("_", "-") in _RESERVED_FLAGS
            or type(value) not in {str, int, float}
            or (type(value) is float and not isfinite(value))
            or not str(value).strip() or str(value).startswith("--") or len(str(value)) > 512
            or any(ord(ch) < 32 for ch in str(value))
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
    )


def _substitute_arm_id(text: str, arm_id: str) -> str:
    return text.replace("{arm_id}", arm_id)


def _substitute_argv(argv: Sequence[str], arm_id: str) -> tuple[str, ...]:
    return tuple(_substitute_arm_id(str(tok), arm_id) for tok in argv)


def _substitute_env(env: Mapping[str, Any], arm_id: str) -> dict[str, str]:
    return {str(k): _substitute_arm_id(str(v), arm_id) for k, v in env.items()}


@dataclass(frozen=True, slots=True)
class ArmSpec:
    arm_id: str
    argv: tuple[str, ...] = ()
    overrides: Mapping[str, str | int | float] = field(default_factory=dict)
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


@dataclass(frozen=True, slots=True)
class MultiArmRecipe:
    study_id: str
    eval_contract_id: str
    arms: tuple[ArmSpec, ...]
    schema_version: str | None = None
    ignored_keys: tuple[str, ...] = ()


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


def _compile_v23_stages(arm: ArmSpec, *, strict: bool) -> tuple[d.StageSpec, ...]:
    compiled: list[d.StageSpec] = []
    stage_override_map = dict(arm.stage_overrides or {})
    default_override_target: str | None = None
    if arm.overrides:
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
        merged = dict(raw_stage)
        stage_patch = stage_override_map.get(stage_id)
        extra_flag_overrides: dict[str, Any] = {}
        if stage_patch is not None:
            if not isinstance(stage_patch, Mapping):
                raise ValueError(f"Arm {arm.arm_id!r} stage_overrides[{stage_id!r}] must be a mapping")
            if all(str(k).startswith("--") for k in stage_patch):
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
                    else:
                        merged[key] = val

        role = str(merged.get("role") or _infer_stage_role(stage_id))
        raw_argv = merged.get("argv", ())
        if isinstance(raw_argv, str) or not isinstance(raw_argv, Sequence):
            raise ValueError(f"Arm {arm.arm_id!r} stage {stage_id!r} argv must be a list of strings")
        argv = _substitute_argv(raw_argv, arm.arm_id)
        flag_overrides: dict[str, Any] = {}
        if isinstance(merged.get("overrides"), Mapping):
            flag_overrides.update(merged["overrides"])
        if isinstance(merged.get("argv_overrides"), Mapping):
            flag_overrides.update(merged["argv_overrides"])
        if stage_id == default_override_target and arm.overrides:
            flag_overrides.update(arm.overrides)
        flag_overrides.update(extra_flag_overrides)
        applied_overrides: dict[str, str] = {}
        if flag_overrides:
            if role == "score":
                raise ValueError(f"Arm {arm.arm_id!r} score stage {stage_id!r} cannot accept argv overrides")
            argv, applied_overrides = override_argv_flags(argv, flag_overrides)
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
            resources = _resources_from_mapping(raw_res, strict=strict)
        else:
            resources = d.ResourceSpec(cpu_cores=max(1, arm.cpu_cores), ram_mib=arm.ram_mib)

        raw_timeout = merged.get("timeout_s", arm.timeout_s)
        timeout_s = float(raw_timeout) if raw_timeout is not None else None
        if timeout_s is not None and (not isfinite(timeout_s) or not 0 < timeout_s <= 604800):
            raise ValueError(f"Arm {arm.arm_id!r} stage {stage_id!r} timeout_s must be in (0, 604800]")

        stage_env = _substitute_env({**dict(arm.env), **dict(merged.get("env") or {})}, arm.arm_id)
        needs = tuple(str(dep) for dep in (merged.get("needs") or ()))
        inputs = {str(k): _substitute_arm_id(str(v), arm.arm_id) for k, v in dict(merged.get("inputs") or {}).items()}
        outputs = {str(k): _substitute_arm_id(str(v), arm.arm_id) for k, v in dict(merged.get("outputs") or {}).items()}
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
            cwd=str(merged.get("cwd", ".")),
            cache=cache_mode,
            resources=resources,
            timeout_s=timeout_s,
            checkpoint=dict(merged.get("checkpoint") or {}),
            evaluator_ref=merged.get("evaluator_ref"),
            optional=bool(merged.get("optional", False)),
            priority_boost=parse_priority(merged.get("priority_boost", 0)),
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


def plan_multi_arm(recipe: MultiArmRecipe | Mapping[str, Any]) -> dict[str, tuple[d.StageSpec, ...]]:
    """Compile 1..N experimental arms into validated StageSpec DAGs with collision checks."""
    parsed = _coerce_recipe(recipe)
    if not parsed.arms:
        raise ValueError("Multi-arm recipe requires at least one arm")
    strict = parsed.schema_version == RECIPE_SCHEMA_V23
    seen_ids: set[str] = set()
    planned: dict[str, tuple[d.StageSpec, ...]] = {}
    for arm in parsed.arms:
        if not _ARM_ID.fullmatch(arm.arm_id):
            raise ValueError(f"Invalid arm_id {arm.arm_id!r}")
        if arm.arm_id in seen_ids:
            raise ValueError(f"Duplicate arm_id {arm.arm_id!r}")
        seen_ids.add(arm.arm_id)
        if arm.stages:
            planned[arm.arm_id] = _compile_v23_stages(arm, strict=strict)
            continue
        if not arm.argv:
            raise ValueError(f"Arm {arm.arm_id!r} requires a nonempty fit argv or explicit stages list")
        if not isfinite(arm.timeout_s) or not 0 < arm.timeout_s <= 604800:
            raise ValueError(f"Arm {arm.arm_id!r} timeout_s must be in (0, 604800]")
        substituted_argv = _substitute_argv(arm.argv, arm.arm_id)
        substituted_env = _substitute_env(arm.env, arm.arm_id)
        fit_argv, applied_overrides = override_argv_flags(substituted_argv, arm.overrides)
        fit_resources = build_arm_resources(
            accelerators=arm.accelerators,
            topology=arm.topology,
            vendor=arm.vendor,
            model=arm.model,
            cpu_cores=arm.cpu_cores,
            ram_mib=arm.ram_mib,
            gpu_indices=arm.gpu_indices,
            quiet_host=arm.quiet_host,
        )
        stages: list[d.StageSpec] = []
        fit_needs: tuple[str, ...] = ()
        if arm.preflight_argv:
            stages.append(d.StageSpec(
                "preflight", "preflight", _substitute_argv(arm.preflight_argv, arm.arm_id),
                env=dict(substituted_env), resources=d.ResourceSpec(cpu_cores=max(1, arm.cpu_cores)),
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


def _coerce_recipe(recipe: MultiArmRecipe | Mapping[str, Any]) -> MultiArmRecipe:
    if isinstance(recipe, MultiArmRecipe):
        return recipe
    if not isinstance(recipe, Mapping):
        raise ValueError("Recipe must be a MultiArmRecipe or mapping")
    raw_schema = recipe.get("schema_version")
    if raw_schema is not None and raw_schema != RECIPE_SCHEMA_V23:
        raise ValueError(f"Unsupported recipe schema_version {raw_schema!r}; expected {RECIPE_SCHEMA_V23!r}")
    strict = raw_schema == RECIPE_SCHEMA_V23
    ignored: list[str] = []
    if top_unknown := sorted(set(recipe) - _TOP_KEYS):
        if strict:
            raise ValueError(f"Unknown top-level recipe keys: {top_unknown}")
        ignored.extend(top_unknown)
    common = recipe.get("common", {})
    if not isinstance(common, Mapping):
        raise ValueError("recipe.common must be a mapping")
    if common_unknown := sorted(set(common) - _COMMON_KEYS):
        if strict:
            raise ValueError(f"Unknown keys in recipe.common: {common_unknown}")
        ignored.extend(f"common.{k}" for k in common_unknown)
    study_id = str(recipe.get("study_id") or common.get("study_id") or "").strip()
    contract_id = str(recipe.get("eval_contract_id") or common.get("eval_contract_id") or "").strip()
    if not study_id or not contract_id:
        raise ValueError("Recipe requires study_id and eval_contract_id")
    raw_arms = recipe.get("arms")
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
    default_wave = recipe.get("wave_id", common.get("wave_id"))
    default_priority = parse_priority(recipe.get("priority", common.get("priority", 0)))
    default_parked = bool(recipe.get("start_parked", common.get("start_parked", False)))

    arms: list[ArmSpec] = []
    for idx, item in enumerate(raw_arms):
        if not isinstance(item, Mapping):
            raise ValueError("Each arm entry must be a mapping")
        arm_id = str(item.get("arm_id") or item.get("arm") or "").strip()
        if arm_unknown := sorted(set(item) - _ARM_KEYS):
            if strict:
                raise ValueError(f"Unknown keys in arm {arm_id or idx!r}: {arm_unknown}")
            ignored.extend(f"arms[{arm_id or idx}].{k}" for k in arm_unknown)
        arm_stages_raw = item.get("stages")
        if arm_stages_raw is not None:
            if not isinstance(arm_stages_raw, Sequence) or isinstance(arm_stages_raw, (str, bytes)):
                raise ValueError(f"Arm {arm_id!r} stages must be a list")
            arm_stages = tuple(arm_stages_raw)
        else:
            arm_stages = common_stages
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
            stage_overrides=dict(item.get("stage_overrides", {})),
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
        ))
    return MultiArmRecipe(
        study_id=study_id,
        eval_contract_id=contract_id,
        arms=tuple(arms),
        schema_version=raw_schema,
        ignored_keys=tuple(dict.fromkeys(ignored)),
    )


def _estimate_arm_device_hours(arm: ArmSpec, stages: tuple[d.StageSpec, ...]) -> float:
    return sum(
        s.resources.accelerator_count * (s.timeout_s or 0.0)
        for s in stages
        if s.stage_id not in arm.reuse_stages
    ) / 3600.0


def preview_multi_arm(
    recipe: MultiArmRecipe | Mapping[str, Any],
    *,
    workspace: Path | None = None,
    client: LoopLabClient | None = None,
    allow_gpu_indices: bool = False,
    forbid_dirty_git: bool = False,
) -> dict[str, Any]:
    """Validate a multi-arm recipe without writing to authority or reserving devices."""
    parsed = _coerce_recipe(recipe)
    stage_plans = plan_multi_arm(parsed)
    warnings: list[str] = []
    errors: list[dict[str, Any]] = []
    if parsed.ignored_keys:
        warnings.append(
            f"Ignored unknown keys in legacy recipe: {', '.join(parsed.ignored_keys)} "
            f"(set schema_version: {RECIPE_SCHEMA_V23!r} for strict validation)"
        )

    resolved_workspace = Path(workspace).resolve(strict=True) if workspace is not None else None
    if resolved_workspace is not None and forbid_dirty_git:
        try:
            checked_git_provenance(resolved_workspace, forbid_dirty_git=True)
        except Exception as exc:  # noqa: BLE001 — preview reports all admission blockers
            errors.append({"code": "DIRTY_GIT", "message": str(exc)})

    stages_by_arm: dict[str, list[dict[str, Any]]] = {}
    total_device_hours = 0.0
    for arm in parsed.arms:
        stages = stage_plans[arm.arm_id]
        total_device_hours += _estimate_arm_device_hours(arm, stages)
        if resolved_workspace is not None:
            for finding in lint_stage_argv_paths(stages, resolved_workspace):
                errors.append({"code": "SNAPSHOT_ABSOLUTE_PATH", "arm_id": arm.arm_id, **finding})
        stage_summaries: list[dict[str, Any]] = []
        for spec in stages:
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
            })
        stages_by_arm[arm.arm_id] = stage_summaries

    if client is not None:
        from looplab.clients.cli import _study_context

        try:
            _, study, revision = _study_context(client, parsed.study_id)
            if study.get("state") != "OPEN":
                errors.append({
                    "code": "STUDY_NOT_OPEN",
                    "message": f"Study {parsed.study_id!r} is in state {study.get('state')!r}, not OPEN",
                })
            contracts = {row["eval_contract_id"] for row in revision.get("eval_contracts", ())}
            if parsed.eval_contract_id not in contracts:
                errors.append({
                    "code": "UNKNOWN_CONTRACT",
                    "message": (
                        f"eval_contract_id {parsed.eval_contract_id!r} is not active in study {parsed.study_id!r}. "
                        f"Active contracts: {sorted(contracts)}"
                    ),
                })
            cap = revision.get("budget", {}).get("device_hours_cap")
            spent = float(study.get("device_hours_spent", 0.0))
            if cap is not None and spent + total_device_hours > float(cap):
                errors.append({
                    "code": "BUDGET_EXCEEDED",
                    "message": (
                        f"Estimated device hours ({total_device_hours:.2f}h) plus spent ({spent:.2f}h) "
                        f"exceeds study cap ({float(cap):.2f}h)"
                    ),
                })
        except Exception as exc:  # noqa: BLE001 — preview reports unreachable/missing study cleanly
            errors.append({"code": "STUDY_UNAVAILABLE", "message": str(exc)})

    ready = not errors
    hint = (
        "Recipe is valid; remove --preview to submit all arms."
        if ready
        else "Resolve the errors above before submitting (check absolute paths, contracts, or budget)."
    )
    return {
        "preview": True,
        "ready": ready,
        "schema_version": parsed.schema_version or "legacy",
        "study_id": parsed.study_id,
        "eval_contract_id": parsed.eval_contract_id,
        "arms": [arm.arm_id for arm in parsed.arms],
        "stages_by_arm": stages_by_arm,
        "estimated_device_hours": round(total_device_hours, 4),
        "warnings": warnings,
        "ignored_keys": list(parsed.ignored_keys),
        "errors": errors,
        "next_action": "submit" if ready else "fix_errors",
        "hint": hint,
    }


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
) -> dict[str, Reply]:
    """Snapshot workspace once and submit all planned arms sequentially with per-arm idempotency keys.

    Safe to retry after partial failures or dropped responses: supplying the same ``submission_id``
    (or omitting it for an identical study/protocol/contract/source/recipe) reuses deterministic
    attempt and idempotency keys so already-accepted arms are never duplicated.
    """
    from looplab.clients.cli import _fences, _source_reference, _study_context

    if submission_id is not None and (not isinstance(submission_id, str) or not submission_id.strip()):
        raise ValueError("submission_id must be a non-empty string when provided")
    parsed = _coerce_recipe(recipe)
    stage_plans = plan_multi_arm(parsed)
    resolved_ws = Path(workspace).resolve(strict=True)
    enforce_lint = (
        strict_snapshot_paths
        if strict_snapshot_paths is not None
        else parsed.schema_version == RECIPE_SCHEMA_V23
    )
    if enforce_lint:
        for arm in parsed.arms:
            findings = lint_stage_argv_paths(stage_plans[arm.arm_id], resolved_ws)
            if findings:
                first = findings[0]
                raise ValueError(
                    f"Arm {arm.arm_id!r} stage {first['stage_id']!r}: {first['message']} ({first['hint']})"
                )
    del allow_gpu_indices

    snapshot, study, _ = _study_context(client, parsed.study_id)
    source, provenance, skills = _source_reference(
        resolved_ws,
        snapshot["namespace_id"],
        forbid_dirty_git=forbid_dirty_git,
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
    "build_arm_resources",
    "load_recipe_file",
    "override_argv_flags",
    "parse_priority",
    "plan_multi_arm",
    "preview_multi_arm",
    "submit_multi_arm",
]
