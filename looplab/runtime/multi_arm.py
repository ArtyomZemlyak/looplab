"""Universal 1..N multi-arm StageDAG planner and submitter for arbitrary compute topologies."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
import re
from typing import Any

from looplab.clients.sdk import LoopLabClient, Reply
from looplab.protocol import dto as d

_ARM_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")
_RESERVED_FLAGS = frozenset({
    "--eval-contract-id", "--gpu-indices", "--cuda-visible-devices",
    "--master-port", "--master-addr", "--rdzv-endpoint",
})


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
    gang: int | bool = count if (count > 1 and len(groups) <= 1) else False
    return d.ResourceSpec(
        cpu_cores=cpu_cores,
        ram_mib=ram_mib,
        accelerator_vendor=resolved_vendor,
        accelerator_model=model,
        accelerator_count=count,
        gang=gang,
        topology=topo,
        reserve_node=bool(quiet_host),
        gpu_indices=indices,
    )


@dataclass(frozen=True, slots=True)
class ArmSpec:
    arm_id: str
    argv: tuple[str, ...]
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


@dataclass(frozen=True, slots=True)
class MultiArmRecipe:
    study_id: str
    eval_contract_id: str
    arms: tuple[ArmSpec, ...]


def plan_multi_arm(recipe: MultiArmRecipe | Mapping[str, Any]) -> dict[str, tuple[d.StageSpec, ...]]:
    """Compile 1..N experimental arms into validated StageSpec DAGs with collision checks."""
    parsed = _coerce_recipe(recipe)
    if not parsed.arms:
        raise ValueError("Multi-arm recipe requires at least one arm")
    seen_ids: set[str] = set()
    planned: dict[str, tuple[d.StageSpec, ...]] = {}
    for arm in parsed.arms:
        if not _ARM_ID.fullmatch(arm.arm_id):
            raise ValueError(f"Invalid arm_id {arm.arm_id!r}")
        if arm.arm_id in seen_ids:
            raise ValueError(f"Duplicate arm_id {arm.arm_id!r}")
        seen_ids.add(arm.arm_id)
        if not arm.argv:
            raise ValueError(f"Arm {arm.arm_id!r} requires a nonempty fit argv")
        if not isfinite(arm.timeout_s) or not 0 < arm.timeout_s <= 604800:
            raise ValueError(f"Arm {arm.arm_id!r} timeout_s must be in (0, 604800]")
        fit_argv, applied_overrides = override_argv_flags(arm.argv, arm.overrides)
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
                "preflight", "preflight", tuple(arm.preflight_argv),
                env=dict(arm.env), resources=d.ResourceSpec(cpu_cores=max(1, arm.cpu_cores)),
                timeout_s=min(arm.timeout_s, 1800.0),
                outputs={"preflight": "preflight.json"},
            ))
            fit_needs = ("preflight",)
        stages.append(d.StageSpec(
            "fit", "fit", fit_argv,
            needs=fit_needs,
            argv_overrides=applied_overrides,
            env=dict(arm.env),
            resources=fit_resources,
            timeout_s=arm.timeout_s,
            outputs={"model": "model.json"} if (arm.eval_argv or arm.benchmark_argv) else {},
        ))
        if arm.eval_argv:
            stages.append(d.StageSpec(
                "eval", "postprocess", tuple(arm.eval_argv),
                needs=("fit",),
                inputs={"model": "stage:fit/model"},
                env=dict(arm.env),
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
                "benchmark", "benchmark", tuple(arm.benchmark_argv),
                needs=bench_needs,
                inputs={"model": "stage:fit/model"},
                env=dict(arm.env),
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
    common = recipe.get("common", {})
    if not isinstance(common, Mapping):
        raise ValueError("recipe.common must be a mapping")
    study_id = str(recipe.get("study_id") or common.get("study_id") or "").strip()
    contract_id = str(recipe.get("eval_contract_id") or common.get("eval_contract_id") or "").strip()
    if not study_id or not contract_id:
        raise ValueError("Recipe requires study_id and eval_contract_id")
    raw_arms = recipe.get("arms")
    if not isinstance(raw_arms, Sequence) or isinstance(raw_arms, (str, bytes)) or not raw_arms:
        raise ValueError("Recipe requires a nonempty arms list")
    common_argv = tuple(common.get("argv", ()))
    common_env = dict(common.get("env", {}))
    arms: list[ArmSpec] = []
    for item in raw_arms:
        if not isinstance(item, Mapping):
            raise ValueError("Each arm entry must be a mapping")
        arm_id = str(item.get("arm_id") or item.get("arm") or "").strip()
        argv = tuple(item.get("argv", common_argv))
        raw_indices = item.get("gpu_indices", item.get("gpus", ()))
        if isinstance(raw_indices, str):
            indices = tuple(int(p.strip()) for p in raw_indices.split(",") if p.strip())
        elif isinstance(raw_indices, int):
            indices = ()
        else:
            indices = tuple(int(x) for x in raw_indices)
        accelerators = int(
            item.get(
                "accelerators",
                item["gpus"] if isinstance(item.get("gpus"), int) else common.get("accelerators", 0),
            )
        )
        arms.append(ArmSpec(
            arm_id=arm_id,
            argv=argv,
            overrides=dict(item.get("overrides", {})),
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
        ))
    return MultiArmRecipe(study_id=study_id, eval_contract_id=contract_id, arms=tuple(arms))


def submit_multi_arm(
    client: LoopLabClient,
    recipe: MultiArmRecipe | Mapping[str, Any],
    *,
    workspace: Path,
    forbid_dirty_git: bool = False,
    submission_id: str | None = None,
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
    snapshot, study, _ = _study_context(client, parsed.study_id)
    source, provenance, skills = _source_reference(
        Path(workspace).resolve(strict=True),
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
        est_hours = sum(s.resources.accelerator_count * (s.timeout_s or 0.0) for s in stages) / 3600.0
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
