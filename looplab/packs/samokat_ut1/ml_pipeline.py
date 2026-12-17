"""CPU admission, managed stage plans, artifact pinning, checkpoint validation, and durable export."""

from __future__ import annotations
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import file_digest, sha256
import json
from math import isfinite
import os
import re
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from looplab.adapters.sqlite import connect as connect_journal
from looplab.adapters.compute.accelerators import AcceleratorVendor, SimulatedAcceleratorProvider
from looplab.protocol import commands as c, dto as d
from looplab.protocol.commands import EvalPayload
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.workspace import directory_fd

from .checkpoints import (
    HybridContinuationPassport, VerifiedCheckpointReceipt, can_prune_local_checkpoint, file_identity,
    inspect_fullstate_zip_metadata as inspect_fullstate_zip_metadata,
    select_latest_verified_checkpoint as select_latest_verified_checkpoint, validate_hybrid_continuation,
    verify_checkpoint,
)
from .contracts import (
    train_eval_contract_parity, ModelParamContract, load_param_contract as load_param_contract, matches_contract,
    open_loop_capacity_gate as open_loop_capacity_gate, packing_invariance,
    param_groups_digest as param_groups_digest,
)

if TYPE_CHECKING:
    from looplab.bootstrap import LocalRuntime

PRESETS = {"pilot": 700_000, "full": 7_000_000}
OPEN_CUTS = ("MB3X:a0", "MB3X:b1", "MB3X:full", "Dated-5k", "Live-Cart:10021",
             "Live-Cart:5060", "Query-992k", "Zero-Prefix-575k", "Query-OOT", "val_explore")
PROTECTED_CUTS = {"val_confirm": ("val_confirm",), "NEW19": ("NEW19",)}


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and not (set(value) - set("0123456789abcdef"))


def h200(count: int, *, paired: bool = False, gpu_indices: tuple[int, ...] = ()) -> d.ResourceSpec:
    if type(count) is not int or count not in {1, 2, 4} or paired and count != 4:
        raise ValueError("Request one device, a pair, one four-rank gang, or two atomic pairs")
    return d.ResourceSpec(
        cpu_cores=4 * count, ram_mib=32768 * count, accelerator_vendor="nvidia",
        accelerator_model="H200", accelerator_count=count, accelerator_memory_mib=100 * 1024,
        gpu_indices=gpu_indices, gang=2 if paired else count, topology="2+2" if paired else None, exclusive=count == 4,
    )


def simulated_h200_inventory(
    *, count: int = 4, group_sizes: Sequence[int] | None = None,
) -> SimulatedAcceleratorProvider:
    """Build a CPU-safe simulated 4xH200 inventory that keeps CUDA_VISIBLE_DEVICES empty."""
    return SimulatedAcceleratorProvider(
        AcceleratorVendor.NVIDIA_GPU, count, model="H200", memory_mib=143 * 1024,
        group_sizes=group_sizes, cpu_cores=32, ram_mib=256 * 1024, cpu_only_bindings=True,
    )


@dataclass(frozen=True, slots=True)
class ReadyJob:
    job_id: str
    resources: d.ResourceSpec
    admitted: bool


def ready_jobs(queue: Sequence[ReadyJob], *, free_devices: int) -> tuple[ReadyJob, ...]:
    """Leave a released pair free for a ready four-rank job waiting on the other pair."""
    if not 0 <= free_devices <= 4 or len({job.job_id for job in queue}) != len(queue):
        raise ValueError("Invalid H200 wave inventory or duplicate job ID")
    jobs = tuple(job for job in queue if job.admitted)
    full = next((job for job in jobs if job.resources.accelerator_count == 4), None)
    if full is not None:
        return (full,) if free_devices == 4 else ()
    return tuple(job for job in jobs if job.resources.accelerator_count == 2)[:free_devices // 2]


def causal_cpu_gate(rows: Sequence[Mapping], required_cases: frozenset[str]) -> bool:
    """Compare production traces with fixed prefixes and deliberately changed future inputs."""
    if not required_cases or {row.get("case") for row in rows} != required_cases or len(rows) != len(required_cases):
        return False
    for row in rows:
        try:
            cutoff = row["cutoff"]
            events = row["features"]
            if not events or not all(
                feature["event_time"] <= cutoff and feature["available_time"] <= cutoff
                and feature["scope"] == "allowed" and feature["target_derived"] is False
                for feature in events
            ):
                return False
            if (row["baseline"] != row["future_mutated"] or row["input_before"] == row["input_after"]
                or not all(isinstance(row["baseline"][key], str) and row["baseline"][key]
                           for key in ("features", "candidates", "order", "prediction"))):
                return False
        except (KeyError, TypeError):
            return False
    return True


def _optimizer_mutated(trainable: set[str], steps: object) -> bool:
    if not trainable or not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)) or len(steps) < 2:
        return False
    for step in steps:
        if not isinstance(step, Mapping) or set(step) != trainable or not all(map(_is_sha256, step.values())):
            return False
    return any(steps[-1][name] != steps[0][name] for name in trainable)


def cpu_guards(
    evidence: Mapping, *, param_contract: ModelParamContract | None = None,
    require_packing_invariance: bool = False, minimum_packing_units: int = 1, cart_cap: int = 32,
) -> d.AcceptanceReceipt:
    """Evaluate the bound CPU run's measured traces. Missing coverage holds admission."""
    try:
        frozen = evidence["frozen_steps"]
        ranks = sorted(evidence["gloo_ranks"], key=lambda row: row["rank"])
        names = set(evidence["frozen_tensor_names"])
        trainable = set(evidence["optimizer_tensors"])
        trainable_steps = evidence["trainable_steps"]
        carts, bans = evidence["cart_cases"], evidence["banned_cases"]
        gates = {
            "step_0": bool(evidence["step_0"]["examples"]) and evidence["step_0"]["input_parity"] is True
                      and type(evidence["step_0"]["max_abs"]) in (int, float)
                      and evidence["step_0"]["max_abs"] == 0.0,
            "gloo_ddp": [row["rank"] for row in ranks] == [0, 1] and evidence["ddp_backend"] == "gloo"
                        and all(row["samples"] and row["exit"] == 0 for row in ranks)
                        and set(ranks[0]["samples"]).isdisjoint(ranks[1]["samples"])
                        and _is_sha256(ranks[0]["gradient_digest"]) and _is_sha256(ranks[0]["weights_digest"])
                        and all(ranks[0][key] == ranks[1][key] for key in ("gradient_digest", "weights_digest")),
            "zero_leak": cart_cap in (32, 64) and bool(carts) and all(
                row["before_size"] > cart_cap and 0 < row["after_size"] <= cart_cap
                and row["future_hits"] == row["truncated_hits"] == 0 for row in carts)
                         and bool(bans) and all(row["eligible"] > 0 and not set(row["top5"]) & set(row["banned"])
                                                and len(set(row["top5"])) == len(row["top5"])
                                                == min(5, row["eligible"]) for row in bans),
            "bitwise_frozen": matches_contract(evidence, param_contract, names, trainable)
                              and len(frozen) == 4 and set(frozen[0]) == names
                              and all(_is_sha256(value) for value in frozen[0].values())
                              and all(step == frozen[0] for step in frozen)
                              and bool(trainable) and not names & trainable
                              and _optimizer_mutated(trainable, trainable_steps)
                              and not evidence["frozen_gradients"]
                              and not evidence["shared_storage"],
            "data_leak": causal_cpu_gate(evidence["causal_cases"], frozenset({
                "late_event", "future_label", "future_catalog", "future_join", "test_popularity", "gt_filter",
            })),
            "disjoint_heads": evidence["composition_case"] is True and not evidence["head_intersections"],
        }
        if "train_contract" in evidence or "eval_contract" in evidence:
            gates["train_eval_contract_parity"] = train_eval_contract_parity(
                evidence.get("train_contract"), evidence.get("eval_contract"),
            )
        if require_packing_invariance or "packing_invariance" in evidence:
            gates["packing_invariance"] = packing_invariance(
                evidence.get("packing_invariance"), minimum=minimum_packing_units,
            )
        digest = d.content_digest(evidence)
    except (KeyError, TypeError, IndexError, ValueError, AttributeError, RecursionError):
        return d.AcceptanceReceipt(False, reason="Guard evidence missing or malformed")
    return d.AcceptanceReceipt(all(gates.values()), digest,
                               reason="" if all(gates.values()) else "Mandatory CPU guard failed", payload=gates)


def run_cpu_preflight(
    argv: Sequence[str], *, cwd: Path, input_digest: str, timeout_s: float,
    expected_source_digest: str, frozen_sources: Mapping[str, Path],
    param_contract: ModelParamContract | None = None, require_packing_invariance: bool = False,
    minimum_packing_units: int = 1, snapshot_digest: str | None = None, cart_cap: int = 32,
) -> tuple[d.AcceptanceReceipt, Mapping]:
    """Run the pinned ML checkout's CPU guard driver and require a bound evidence file."""
    if (not argv or not isfinite(timeout_s) or timeout_s <= 0 or not _is_sha256(input_digest)
        or d.content_digest(sha256_manifest(frozen_sources)) != expected_source_digest):
        raise ValueError("CPU preflight requires exact inputs, source and a finite time budget")
    env = {name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL", "TZ") if name in os.environ}
    with TemporaryDirectory(prefix="looplab-ut1-preflight-") as directory:
        output = Path(directory) / "evidence.json"
        subprocess.run(
            list(argv), cwd=cwd, timeout=timeout_s, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**env, "CUDA_VISIBLE_DEVICES": "", "LOOPLAB_INPUT_DIGEST": input_digest,
                 "LOOPLAB_PREFLIGHT_EVIDENCE": str(output),
                 "LOOPLAB_SOURCE_DIGEST": snapshot_digest or expected_source_digest},
        )
        with output.open("rb") as stream:
            raw = stream.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("The CPU evidence exceeds its transport budget")
        bundle = json.loads(raw)
    if (not isinstance(bundle, Mapping) or bundle.get("input_digest") != input_digest
        or bundle.get("source_digest") != (snapshot_digest or expected_source_digest)
        or d.content_digest(sha256_manifest(frozen_sources)) != expected_source_digest):
        raise ValueError("CPU evidence did not bind the frozen source and stage inputs")
    return cpu_guards(bundle, param_contract=param_contract,
                      require_packing_invariance=require_packing_invariance,
                      minimum_packing_units=minimum_packing_units, cart_cap=cart_cap), bundle


@dataclass(frozen=True, slots=True)
class UT1LaunchProfile(d.FrozenDTO):
    examples: int
    count: int
    fit_timeout_s: float
    predict_timeout_s: float


LAUNCH_PROFILES = {
    "pilot_2gpu": UT1LaunchProfile(700_000, 2, 21600, 3600),
    "full_05b_2gpu": UT1LaunchProfile(7_000_000, 2, 72000, 3600),
    "full_05b_4gpu": UT1LaunchProfile(7_000_000, 4, 72000, 3600),
    "full_4b_4gpu": UT1LaunchProfile(7_000_000, 4, 216000, 7200),
}
RECEIPT_OUTPUTS = {
    "fit_complete": "FIT_COMPLETE.json", "progress": "PROGRESS.json",
    "param_manifest": "trainable_param_manifest.json", "checkpoint_receipt": "latest_fullstate.verified.json",
}


def continuation_state(
    handoff_manifest: Mapping, *, attempt_id: str, checkpoint: Mapping, verified_facts: Sequence[str],
) -> dict:
    """A note never authorizes a restore. Bind every continuation to verified output and fact identities."""
    facts = handoff_manifest.get("fact_refs")
    note = handoff_manifest.get("agent_note", "")
    step = checkpoint.get("global_step")
    if (handoff_manifest.get("attempt_id") != attempt_id or type(step) is not int or step <= 0
            or type(handoff_manifest.get("last_step")) is not int or handoff_manifest["last_step"] != step
            or not _is_sha256(checkpoint.get("sha256"))
            or handoff_manifest.get("checkpoint_sha256") != checkpoint["sha256"]
            or not checkpoint.get("config_fingerprint")
            or handoff_manifest.get("config_fingerprint") != checkpoint["config_fingerprint"]
            or not isinstance(facts, (list, tuple)) or not all(isinstance(f, str) and f for f in facts)
            or not set(facts) <= set(verified_facts) or not isinstance(note, str) or len(note) > 2048):
        raise ValueError("Handoff does not match verified continuation evidence")
    return {"attempt_id": attempt_id, "next_update": step + 1, "checkpoint_sha256": checkpoint["sha256"],
            "config_fingerprint": checkpoint["config_fingerprint"], "fact_refs": tuple(facts), "agent_note": note}


def validate_fit_outputs(
    stage: d.StageRun, outputs: Mapping, store, access: d.AccessContext, *, runtime, runner,
) -> None:
    from looplab.runtime.bash_reconcile import read_output_receipt

    if stage.role != "fit" or not stage.spec or not stage.spec.checkpoint.get("receipt_profile"):
        return
    receipts = {}
    for key in RECEIPT_OUTPUTS:
        tree = outputs.get(key)
        if not tree or tree.is_directory or len(tree.entries) != 1:
            raise ValueError("Missing fit receipt")
        row = read_output_receipt(d.ArtifactRef(tree.entries[0].sha256), store, access)
        if row.get("attempt_id") != stage.attempt_id:
            raise ValueError("Receipt belongs to a different attempt")
        receipts[key] = row
    fit = receipts["fit_complete"]
    checkpoint = receipts["checkpoint_receipt"]
    step = fit.get("global_step")
    weights = fit.get("weights_sha256")
    if (type(step) is not int or step <= 0 or step < stage.spec.checkpoint.get("next_update", 1)
            or any(type(r.get("global_step")) is not int or r["global_step"] != step
                   for r in (receipts["progress"], checkpoint))
            or not _is_sha256(weights) or not _is_sha256(checkpoint.get("sha256"))
            or type(checkpoint.get("world_size")) is not int
            or checkpoint["world_size"] != stage.spec.resources.accelerator_count
            or not isinstance(checkpoint.get("plan_contract_fp"), str) or not checkpoint["plan_contract_fp"].strip()
            or stage.spec.checkpoint.get("plan_contract_fp") not in (None, checkpoint["plan_contract_fp"])
            or not _is_sha256(receipts["param_manifest"].get("manifest_sha256"))
            or fit.get("available") is not True or checkpoint.get("available") is not True
            or not fit.get("weights_uri") or not checkpoint.get("path")):
        raise ValueError("Incomplete fit or checkpoint receipt")
    snapshot = runtime.authority.snapshot(d.AuthorityQuery(access.namespace_id), access)
    attempt = next(a for a in snapshot.attempts if a.attempt_id == stage.attempt_id)
    if checkpoint["config_fingerprint"] != attempt.applied_config_digest:
        raise ValueError("Unexpected fit configuration")
    policy = runner.guard_policy(attempt.applied_config_digest)
    expected = (policy.get("param_contract") or {}).get("manifest_sha256")
    if expected and receipts["param_manifest"]["manifest_sha256"] != expected:
        raise ValueError("Parameter manifest differs from the frozen contract")
    for uri, digest in ((fit["weights_uri"], weights), (checkpoint["path"], checkpoint["sha256"])):
        if not isinstance(uri, str) or not Path(uri).is_absolute() or Path(uri).is_symlink() or not Path(uri).is_file():
            raise ValueError("Missing or invalid model location")
        with Path(uri).open("rb") as stream:
            before = file_identity(os.fstat(stream.fileno()))
            if (file_digest(stream, "sha256").hexdigest() != digest
                    or before != file_identity(os.fstat(stream.fileno()))
                    or before != file_identity(Path(uri).lstat())):
                raise ValueError("Model or checkpoint digest mismatch")
    if "handoff_manifest" in fit:
        if not isinstance(fit["handoff_manifest"], Mapping):
            raise ValueError("Malformed handoff")
        continuation_state(fit["handoff_manifest"], attempt_id=stage.attempt_id, checkpoint=checkpoint,
                           verified_facts=snapshot.study_fact_refs.get(attempt.study_id, ()))


def default_ut1_protocol_spec(
    *, closure_sha256: str, endpoint: str = "IC ProductRecall@200",
    protected: Sequence[d.EvalContract] = (),
) -> c.ProtocolSpec:
    if not _is_sha256(closure_sha256) or any(
        row.inferential_tier == d.InferentialTier.EXPLORATORY or not row.protected_release_digest for row in protected
    ):
        raise ValueError("Supply the pinned open scorer and complete protected contracts")
    return c.ProtocolSpec(eval_contracts=(d.EvalContract("open", closure_sha256, "val_explore", endpoint), *protected))


def _override_flags(argv: Sequence[str], changes: Mapping | None) -> tuple[tuple[str, ...], dict[str, str]]:
    """Replace scalar options without evaluating shell syntax or guessing boolean flag arity."""
    if changes is None:
        return tuple(argv), {}
    if (not isinstance(changes, Mapping) or len(changes) > 64 or "--" in argv
            or any(not isinstance(arg, str) for arg in argv)):
        raise ValueError("Expected bounded scalar flags before any argument separator")
    if not changes:
        return tuple(argv), {}
    result = list(argv)
    if result and Path(result[0]).name in {"sh", "bash", "dash", "zsh", "ksh"} and any(
        arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:] for arg in result[1:]
    ):
        raise ValueError("Cannot apply argv overrides to an inline shell -c command")
    applied = {}
    for flag, value in changes.items():
        if (not isinstance(flag, str) or not re.fullmatch(r"--[a-zA-Z][a-zA-Z0-9_-]{0,95}", flag)
                or flag.replace("_", "-") in {"--resume-fullstate", "--next-update", "--ignore-config-fingerprint",
                                             "--eval-contract-id", "--gpu-indices", "--cuda-visible-devices"}
                or type(value) not in {str, int, float} or type(value) is float and not isfinite(value)
                or not str(value).strip() or str(value).startswith("--") or len(str(value)) > 512
                or any(ord(char) < 32 for char in str(value))):
            raise ValueError("Expected a non-reserved long option and a finite scalar value")
        normalized = flag.replace("_", "-")
        if any(
            arg.partition("=")[0].replace("_", "-") == normalized and arg.partition("=")[0] != flag
            for arg in result
        ):
            raise ValueError("Option spelling conflicts with an underscore or hyphen variant in template")
        positions = [i for i, arg in enumerate(result) if arg.partition("=")[0] == flag]
        if len(positions) > 1:
            raise ValueError("Duplicate option in template")
        if positions:
            i = positions[0]
            width = 1 if "=" in result[i] else 2
            if i == 0 or width == 2 and (i+1 == len(result) or result[i+1].startswith("--")):
                raise ValueError("Cannot replace a switch without a scalar value")
            result[i:i+width] = [flag, str(value)]
        else:
            result.extend((flag, str(value)))
        applied[flag] = str(value)
    if len(d.canonical_json(applied)) > 8192:
        raise ValueError("Overrides exceed eight KiB")
    return tuple(result), applied


def stage_plan(
    commands: Mapping[str, Sequence[str]], *, count: int | None = None, timeout_s: float | None = None,
    paired: bool = False, profile: str | None = None,
    fit_timeout_s: float | None = None, predict_timeout_s: float | None = None,
    fit_outputs: Mapping[str, str] | None = None, predict_outputs: Mapping[str, str] | None = None,
    fit_env: Mapping[str, str] | None = None, predict_env: Mapping[str, str] | None = None,
    fit_cwd: str = ".", predict_cwd: str = ".", plan_contract_fp: str | None = None,
    gpu_indices: tuple[int, ...] = (), fit_overrides: Mapping | None = None, predict_overrides: Mapping | None = None,
) -> tuple[d.StageSpec, ...]:
    """Bind launch settings, including the actual producer-to-consumer artifact edge."""
    if profile is not None and profile not in LAUNCH_PROFILES:
        raise ValueError("Unknown launch profile")
    launch = LAUNCH_PROFILES[profile or "pilot_2gpu"]
    if profile and (count not in {None, launch.count} or paired):
        raise ValueError("Profile conflicts with the requested topology")
    resources = h200(launch.count if count is None else count, paired=paired, gpu_indices=gpu_indices)
    if profile == "full_4b_4gpu":
        # Open L0 allocation needs a whole node, without claiming physical isolation.
        resources = replace(resources, reserve_node=True, exclusive=False)
    fit = fit_timeout_s if fit_timeout_s is not None else timeout_s
    predict = predict_timeout_s if predict_timeout_s is not None else timeout_s
    fit = launch.fit_timeout_s if fit is None else fit
    predict = launch.predict_timeout_s if predict is None else predict
    if (any(type(t) not in (int, float) or not isfinite(t) or t <= 0 for t in (fit, predict))
        or any(not commands.get(role) or isinstance(commands[role], str) for role in ("fit", "predict"))):
        raise ValueError("The plan requires fit and prediction commands and a bounded deadline")
    full = profile in {"full_4b_4gpu", "full_05b_2gpu"}
    checkpoint = {"receipt_profile": profile} if full else {}
    if plan_contract_fp is not None:
        if not full or not isinstance(plan_contract_fp, str) or not plan_contract_fp.strip():
            raise ValueError("A plan fingerprint requires a full profile and a nonempty value")
        checkpoint["plan_contract_fp"] = plan_contract_fp
    if fit_outputs is None:
        fit_outputs = RECEIPT_OUTPUTS if full else {"model": "model.pt", "fullstate": "fullstate"}
    if full and (not RECEIPT_OUTPUTS.keys() <= fit_outputs.keys() or "model" in fit_outputs):
        raise ValueError("Full fit requires receipt outputs")
    inputs = {name: "stage:fit/" + name for name in (("model",) if "model" in fit_outputs else fit_outputs)}
    fit_argv, fit_flags = _override_flags(commands["fit"], fit_overrides)
    predict_argv, predict_flags = _override_flags(commands["predict"], predict_overrides)
    stages = (
        d.StageSpec("fit", role="fit", argv=fit_argv, argv_overrides=fit_flags, resources=resources,
                    cwd=fit_cwd, env=fit_env or {}, timeout_s=fit, outputs=fit_outputs,
                    checkpoint=checkpoint),
        d.StageSpec("predict", needs=("fit",), role="predict", argv=predict_argv, argv_overrides=predict_flags,
                    resources=resources,
                    cwd=predict_cwd, env=predict_env or {}, timeout_s=predict, inputs=inputs,
                    outputs=predict_outputs if predict_outputs is not None else {"predictions": "predictions"}),
    )
    if not all(stage.valid_environment() for stage in stages):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid stage environment")
    return stages


def score_only(
    parent_id: str, attempt_id: str, experiment_id: str, contract_id: str, predictions_ref: str,
) -> EvalPayload:
    if not _is_sha256(predictions_ref):
        raise ValueError("Score-only requires the frozen prediction digest")
    stage = d.StageSpec("score", role="score", evaluator_ref=f"contract:{contract_id}",
                        inputs={"predictions": f"artifact:{predictions_ref}"}, outputs={"score": "score.json"},
                        cache="disabled")
    return EvalPayload(attempt_id, parent_id, contract_id, (stage,), experiment_id)


def validate_resume(
    previous: Mapping, restored: Mapping, *, checkpoint_files: Mapping[str, Path], previous_terminal: bool,
) -> int:
    """Return the next optimizer update only after exact all-rank restore evidence."""
    names = ("model", "optimizer", "scheduler", "scaler", "rng_by_rank", "sampler", "cursor", "accumulation",
             "world_size", "exposure", "seed", "next_update", "schedule", "protocol_digest")
    if previous_terminal is not True or any(
        key not in previous or key not in restored or d.canonical_json(previous[key]) != d.canonical_json(restored[key])
        for key in names
    ):
        raise ValueError("Fullstate restore diverged or the prior attempt still holds custody")
    if (type(previous["next_update"]) is not int or previous["next_update"] < 1
        or type(previous["world_size"]) is not int or previous["world_size"] not in {2, 4}
        or set(previous["rng_by_rank"]) != set(
            map(str, range(previous["world_size"]))
        ) or previous.get("dry_run_passed") is not True or restored.get("dry_run_passed") is not True
        or not checkpoint_files or sha256_manifest(checkpoint_files) != previous.get("files")):
        raise ValueError("Fullstate checkpoint or restore receipt is incomplete")
    return previous["next_update"]


def profile_gpu(*, samples: int = 5, run: Callable = subprocess.run) -> tuple[str, str]:
    if not 1 <= samples <= 60:
        raise ValueError("GPU profiling must be bounded")
    dmon = run(["nvidia-smi", "dmon", "-s", "um", "-c", str(samples)], text=True, capture_output=True,
               timeout=samples + 10, check=True).stdout
    devices = run(["nvidia-smi", "--query-gpu=index,uuid,memory.used,memory.total",
                   "--format=csv,noheader,nounits"], text=True, capture_output=True, timeout=10, check=True).stdout
    return dmon, devices


def parse_gpu_telemetry(dmon_text: str, devices_text: str) -> dict[str, object]:
    """Parse raw nvidia-smi dmon and device CSV into structured SM/mem/VRAM evidence."""
    samples: list[dict[str, int]] = []
    for line in dmon_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) >= 3 and all(token.isdigit() for token in parts[:3]):
            samples.append({"gpu": int(parts[0]), "sm_pct": int(parts[1]), "mem_pct": int(parts[2])})
    devices: list[dict[str, object]] = []
    for line in devices_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        cols = [col.strip() for col in stripped.split(",")]
        if len(cols) != 4 or not cols[0].isdigit() or not cols[2].isdigit() or not cols[3].isdigit():
            raise ValueError("Malformed nvidia-smi device query output")
        devices.append({
            "index": int(cols[0]), "uuid": cols[1],
            "vram_used_mib": int(cols[2]), "vram_total_mib": int(cols[3]),
        })
    if not devices:
        raise ValueError("GPU telemetry requires at least one reported device")
    return {
        "samples": samples,
        "devices": devices,
        "max_sm_pct": max((row["sm_pct"] for row in samples), default=0),
        "max_mem_pct": max((row["mem_pct"] for row in samples), default=0),
        "max_vram_used_mib": max(int(row["vram_used_mib"]) for row in devices),
        "vram_total_mib": sum(int(row["vram_total_mib"]) for row in devices),
    }


def profile_gpu_json(*, samples: int = 5, run: Callable = subprocess.run) -> dict[str, object]:
    """Collect and parse bounded nvidia-smi dmon + VRAM telemetry into JSON evidence."""
    dmon, devices = profile_gpu(samples=samples, run=run)
    return parse_gpu_telemetry(dmon, devices)


def sha256_manifest(files: Mapping[str, Path]) -> dict[str, dict[str, int | str]]:
    if not files:
        raise ValueError("An archive requires files")
    entries = {}
    for name, file in sorted(files.items()):
        alias = Path(name)
        if alias.is_absolute() or ".." in alias.parts or not alias.parts or not file.is_file() or file.is_symlink():
            raise ValueError("Archive entries must name regular files and have relative paths")
        with file.open("rb") as stream:
            digest, size = file_digest(stream, "sha256").hexdigest(), stream.tell()
        entries[name] = {"sha256": digest, "size": size}
    return entries


def verify_s3_release(
    actor: d.AccessContext, destination: str, manifest: Mapping, *, approval_digest: str,
    readback: Callable[[str, str], Mapping],
) -> dict[str, str]:
    if (actor.role != "owner" or not actor.session_id or not manifest or not destination.startswith("s3://")
        or approval_digest != d.content_digest((actor.namespace_id, destination, manifest))):
        raise ValueError("S3 disposition requires the exact owner-approved destination and manifest")
    versions = {}
    for name, expected in manifest.items():
        remote = readback(destination, name)
        if (not remote.get("version") or remote.get("sha256") != expected["sha256"]
            or remote.get("size") != expected["size"]):
            raise ValueError(f"S3 readback differs for {name}")
        versions[name] = remote["version"]
    return versions


def paired_scoring(
    control: Sequence[Mapping], treatment: Sequence[Mapping], *, seed: int, replicates: int,
) -> dict[tuple[str, ...], d.JSONMap]:
    """Align the same populations by row key and keep each endpoint in its own family."""
    from looplab.packs.trust.stats import paired_bootstrap

    identity = ("release", "mode", "cohort", "endpoint", "row_key")
    comparable = ("gt", "eligible", "mask", "support", "normalization", "user")

    def index(rows: Sequence[Mapping]) -> dict:
        keyed = {}
        for row in rows:
            key = tuple(row[name] for name in identity)
            if key in keyed or not all(isinstance(item, str) and item for item in key):
                raise ValueError("Scored rows contain incomplete or duplicate keys")
            keyed[key] = row
        return keyed

    left, right = index(control), index(treatment)
    if not left or left.keys() != right.keys():
        raise ValueError("Paired scoring requires equal row-key populations")
    groups: dict[tuple[str, ...], list[tuple[float, float, str]]] = {}
    for key in sorted(left):
        before, after = left[key], right[key]
        if any(before[name] != after[name] for name in comparable):
            raise ValueError("Paired rows have different ground truth, support, or eligibility")
        if before["eligible"]:
            groups.setdefault(key[:-1], []).append((before["value"], after["value"], before["user"]))
    result = {}
    for key, rows in groups.items():
        before, after, users = zip(*rows, strict=True)
        ci = paired_bootstrap(after, before, clusters=users, seed=seed, replicates=replicates)
        result[key] = {**d.to_wire(ci), "n_train_runs": 1, "between_run_variance_known": False}
    return result


def resume_plan(
    stages: tuple[d.StageSpec, ...], previous: Mapping, restored: Mapping, *,
    checkpoint_files: Mapping[str, Path], previous_terminal: bool, resume_argv: tuple[str, ...],
    checkpoint_path: str | Path | None = None, resume_flag: str = "--resume-fullstate",
    append_next_update: bool = False, passport: HybridContinuationPassport | None = None,
) -> tuple[d.StageSpec, ...]:
    """Resume only the exact file inspected by the dry-run verifier."""
    next_update = validate_resume(previous, restored, checkpoint_files=checkpoint_files,
                                  previous_terminal=previous_terminal)
    if sum(stage.role == "fit" for stage in stages) != 1 or not resume_argv:
        raise ValueError("A continuation needs one fit stage and explicit restore argv")
    fit = next(stage for stage in stages if stage.role == "fit")
    if fit.argv_overrides:
        raise ValueError("Continuation requires explicit verified resume_argv without fit overrides")
    if fit.resources.accelerator_count != previous["world_size"]:
        raise ValueError("Restore world size does not match the execution plan")
    checkpoint = {"next_update": next_update, "manifest": d.content_digest(previous["files"])}
    if any(arg.split("=")[0] in {resume_flag, "--resume-fullstate", "--next-update"} for arg in resume_argv):
        raise ValueError("Duplicate resume option")
    if passport is not None:
        validate_hybrid_continuation(passport)
        if passport.resume_step != next_update - 1 or len(passport.prefix_counters_by_rank) != previous["world_size"]:
            raise ValueError("Continuation counters do not match")
        checkpoint["passport"] = d.to_wire(passport)
    elif any(arg.split("=")[0] == "--ignore-config-fingerprint" for arg in resume_argv):
        raise ValueError("Hybrid continuation requires an audited passport")
    if checkpoint_path is not None:
        path = Path(checkpoint_path).absolute()
        if (path not in {file.absolute() for file in checkpoint_files.values()} or not resume_flag.startswith("--")
            or previous.get("global_step") != next_update - 1 or restored.get("global_step") != next_update - 1):
            raise ValueError("Resume file or next update was not verified")
        checkpoint["checkpoint_path"] = str(path)
        argv = (*resume_argv, resume_flag, str(path))
    elif append_next_update:
        argv = (*resume_argv, "--next-update", str(next_update))
    else:
        raise ValueError("Provide checkpoint_path or explicitly opt in to legacy --next-update")
    return tuple(replace(stage, argv=argv, cache="disabled", checkpoint={**stage.checkpoint, **checkpoint})
                 if stage.role == "fit" else stage for stage in stages)


class ArtifactPinRegistry:
    """Durable pin ledger preventing cleanup of active baselines, checkpoints, or pending rescoring artifacts."""

    def __init__(
        self, path: Path, *, confirm_storage: Callable[[VerifiedCheckpointReceipt], Mapping] | None = None,
    ) -> None:
        self.confirm_storage = confirm_storage
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(connect_journal(self.path)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS artifact_pins (
                    pin_id TEXT PRIMARY KEY, target_id TEXT NOT NULL, target_path TEXT,
                    holder TEXT NOT NULL, reason TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
                )
            """)

    def pin(
        self, target_id: str, *, holder: str, reason: str, target_path: Path | None = None,
        pin_id: str | None = None,
    ) -> str:
        if not target_id or not holder or not reason:
            raise ValueError("Artifact pin requires target_id, holder, and reason")
        resolved_path = str(target_path.resolve()) if target_path is not None else None
        identity = pin_id or d.content_digest((target_id, holder, reason, resolved_path))
        with closing(connect_journal(self.path, isolation_level=None)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT target_id, target_path, holder, reason FROM artifact_pins WHERE pin_id=?",
                               (identity,)).fetchone()
            if prior and prior != (target_id, resolved_path, holder, reason):
                raise ValueError("Pin identity already binds another target")
            db.execute(
                "INSERT INTO artifact_pins (pin_id, target_id, target_path, holder, reason, active) "
                "VALUES (?, ?, ?, ?, ?, 1) "
                "ON CONFLICT(pin_id) DO UPDATE SET active = 1",
                (identity, target_id, resolved_path, holder, reason),
            )
        return identity

    def unpin(self, pin_id: str) -> bool:
        with closing(connect_journal(self.path)) as db, db:
            return db.execute(
                "UPDATE artifact_pins SET active=0 WHERE pin_id=? AND active=1 AND holder!='rotation'", (pin_id,),
            ).rowcount == 1

    def active_pins(self, target_id: str | None = None) -> tuple[dict[str, object], ...]:
        with closing(connect_journal(self.path)) as db:
            if target_id is None:
                rows = db.execute(
                    "SELECT pin_id, target_id, target_path, holder, reason FROM artifact_pins WHERE active = 1",
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT pin_id, target_id, target_path, holder, reason FROM artifact_pins "
                    "WHERE active = 1 AND target_id = ?",
                    (target_id,),
                ).fetchall()
        return tuple(
            {"pin_id": row[0], "target_id": row[1], "target_path": row[2], "holder": row[3], "reason": row[4]}
            for row in rows
        )

    def pin_checkpoint(self, local: VerifiedCheckpointReceipt) -> str:
        if not local.valid():
            raise ValueError("Invalid local receipt")
        return self.pin(local.sha256, holder="rotation", reason="awaiting verified mirror",
                        target_path=Path(local.path))

    def preserve_stop(
        self, receipt: VerifiedCheckpointReceipt, *, step: int, destination: Path, holder: str,
    ) -> str:
        """Keep a stopped training state independent of later trainer rotation. Never replace a link."""
        path = Path(receipt.path)
        stop = json.loads((path.parent / "STOPPED_AFTER_STEP.json").read_bytes())
        if (receipt.global_step != step or stop.get("stopped_at_step") != step
                or stop.get("fullstate_ckpt") != str(path) or not path.is_absolute()
                or stop.get("config_fingerprint") != receipt.config_fingerprint
                or stop.get("plan_contract_fp") != receipt.plan_contract_fp
                or not verify_checkpoint(path, receipt)):
            raise ValueError("Unverified stop checkpoint")
        if not holder or destination.is_symlink() or destination.absolute() == path:
            raise ValueError("Choose a separate preservation path and holder")
        if not destination.exists():
            os.link(path, destination, follow_symlinks=False)
        if not destination.samefile(path) or destination.is_symlink():
            raise ValueError("Preservation path belongs to another checkpoint")
        return self.pin(receipt.sha256, target_path=destination, holder=holder, reason=f"resume step {step}")

    def mirror_checkpoint(
        self, local: VerifiedCheckpointReceipt,
        publish: Callable[[VerifiedCheckpointReceipt], VerifiedCheckpointReceipt],
    ) -> VerifiedCheckpointReceipt:
        """Hold local bytes through publication, including failed writes and interrupted retries."""
        pin = self.pin_checkpoint(local)
        path = Path(local.path)
        if not verify_checkpoint(path, local):
            raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Invalid local checkpoint")
        durable = publish(local)
        self._verify_mirror(local, durable)
        with closing(connect_journal(self.path)) as db, db:
            db.execute("UPDATE artifact_pins SET active=0 WHERE pin_id=? AND holder='rotation'", (pin,))
        return durable

    def _verify_mirror(
        self, local: VerifiedCheckpointReceipt, durable: VerifiedCheckpointReceipt | None, *, is_final: bool = False,
    ) -> None:
        proof = self.confirm_storage(durable) if self.confirm_storage and durable else None
        allowed, reason = can_prune_local_checkpoint(local, durable, is_final=is_final, storage_confirmation=proof)
        if not allowed or durable is None:
            raise ProtocolError(ErrorCode.RESOURCE_BUSY, reason)
        path, mirror = Path(local.path), Path(durable.path)
        if path.samefile(mirror) or not verify_checkpoint(mirror, durable) or not verify_checkpoint(path, local):
            raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Checkpoint readback mismatch")

    def prune_checkpoint(
        self, local: VerifiedCheckpointReceipt, durable: VerifiedCheckpointReceipt | None, *, is_final: bool = False,
    ) -> bool:
        pin = self.pin_checkpoint(local)
        self._verify_mirror(local, durable, is_final=is_final)
        return self._cleanup(local.sha256, Path(local.path), pin)

    def cleanup_target(self, target_id: str, path: Path) -> bool:
        return self._cleanup(target_id, path, None)

    def prune_disposable_fullstates(
        self, output_dir: Path, *, run_name: str, arm_name: str,
    ) -> list[dict[str, int | str]]:
        """Discard only unpinned, single-link optimizer snapshots of a completed pilot."""
        from .open8 import digest

        out = Path(output_dir)
        removed: list[dict[str, int | str]] = []
        pattern = re.compile(re.escape(run_name) + r"_(step[0-9]+|final)_fullstate\.pt\Z")
        with directory_fd(out) as parent, closing(connect_journal(self.path, isolation_level=None)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            held = db.execute("SELECT target_id, target_path FROM artifact_pins WHERE active=1").fetchall()
            pinned_digests = {target for target, _ in held if _is_sha256(target)}
            candidates = []
            for path in sorted(out.glob("*fullstate.pt")):
                if not pattern.fullmatch(path.name):
                    continue
                info = path.lstat()
                if path.is_symlink() or not path.is_file() or info.st_nlink != 1:
                    raise ValueError("Shared or unsafe checkpoint")
                resolved = path.resolve()
                for target, name in held:
                    pinned_path = Path(name).resolve() if name else None
                    if (
                        (pinned_path and (
                            resolved.is_relative_to(pinned_path) or pinned_path.is_relative_to(resolved)
                            or path.is_relative_to(name) or Path(name).is_relative_to(path)
                        ))
                        or target in (str(path), str(resolved), path.name, run_name, arm_name)
                    ):
                        raise ValueError("Pinned checkpoint")
                if pinned_digests and digest(path) in pinned_digests:
                    raise ValueError("Pinned checkpoint digest")
                candidates.append((path.name, info))
            for name, info in candidates:
                now = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not os.path.samestat(info, now) or now.st_ctime_ns != info.st_ctime_ns:
                    raise ValueError("Checkpoint changed during verification")
                os.unlink(name, dir_fd=parent)
                removed.append({"name": name, "bytes": info.st_size})
        return removed

    def _cleanup(self, target_id: str, path: Path, rotation_pin: str | None) -> bool:
        if path.is_symlink():
            raise ValueError("Refusing to clean a symlink")
        resolved = path.resolve()
        with closing(connect_journal(self.path, isolation_level=None)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if rotation_pin:
                db.execute("UPDATE artifact_pins SET active=0 WHERE pin_id=? AND holder='rotation'", (rotation_pin,))
            for target, name in db.execute("SELECT target_id, target_path FROM artifact_pins WHERE active=1"):
                if target == target_id or name and (
                    resolved.is_relative_to(name) or Path(name).is_relative_to(resolved)
                ):
                    raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Cleanup refused: target is pinned")
            if not resolved.exists():
                return False
            if rotation_pin is None and (resolved.name.endswith("fullstate.pt") or
                                         resolved.is_dir() and any(resolved.rglob("*fullstate.pt"))):
                raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Fullstate cleanup requires a verified mirror")
            if resolved.is_dir():
                shutil.rmtree(resolved)
            else:
                resolved.unlink()
            return True


class UT1MLRunner:
    """End-to-end server runner for CPU preflight gates, H200 stage waves, score-only reuse, and S3 release."""

    def __init__(self, state_dir: Path, pins: ArtifactPinRegistry) -> None:
        self.state_dir = state_dir.resolve()
        self.pins = pins
        self._db_path = self.state_dir / "ut1_cpu_evidence.sqlite"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with closing(connect_journal(self._db_path)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS cpu_evidence (
                    input_digest TEXT PRIMARY KEY, payload BLOB NOT NULL
                )
            """)
            db.execute("CREATE TABLE IF NOT EXISTS guard_contracts (config TEXT PRIMARY KEY, policy BLOB NOT NULL)")
        self._runtime: LocalRuntime | None = None

    def guard_policy(self, config: str) -> dict:
        with closing(connect_journal(self._db_path)) as db:
            row = db.execute("SELECT policy FROM guard_contracts WHERE config=?", (config,)).fetchone()
        return json.loads(row[0]) if row else {}

    def bind_policy(self, stages: tuple[d.StageSpec, ...], policy: Mapping) -> tuple[d.StageSpec, ...]:
        token = d.content_digest(policy)
        stages = tuple(replace(stage, checkpoint={**stage.checkpoint, "policy_digest": token}) for stage in stages)
        with closing(connect_journal(self._db_path)) as db, db:
            db.execute("INSERT OR IGNORE INTO guard_contracts VALUES (?,?)",
                       (d.content_digest(stages), d.canonical_json(policy)))
        return stages

    def attach(self, runtime: LocalRuntime) -> None:
        self._runtime = runtime

    def _require_runtime(self) -> LocalRuntime:
        if self._runtime is None:
            raise RuntimeError("UT1MLRunner is not attached to a LocalRuntime")
        return self._runtime

    def read_cpu_evidence(self, input_digest: str) -> Mapping | None:
        with closing(connect_journal(self._db_path)) as db:
            row = db.execute(
                "SELECT payload FROM cpu_evidence WHERE input_digest = ?", (input_digest,),
            ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def record_cpu_evidence(self, input_digest: str, evidence: Mapping) -> str:
        if not _is_sha256(input_digest):
            raise ValueError("CPU evidence requires a 64-hex stage input_digest")
        if evidence.get("input_digest") != input_digest or not _is_sha256(evidence.get("source_digest")):
            raise ValueError("CPU evidence must already bind the exact input and source digests")
        raw = d.canonical_json(evidence)
        with closing(connect_journal(self._db_path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO cpu_evidence (input_digest, payload) VALUES (?, ?)", (input_digest, raw),
            )
            saved = db.execute("SELECT payload FROM cpu_evidence WHERE input_digest=?", (input_digest,)).fetchone()
            if saved != (raw,):
                raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Frozen CPU evidence changed")
        return sha256(raw).hexdigest()

    def satisfy_cpu_gates(
        self, study_id: str, *,
        evidence_builder: Callable[[d.Obligation], Mapping] | None = None,
        builtin_inputs: Callable[[d.Obligation], Mapping] | None = None,
        preflight_argv: Sequence[str] | None = None,
        cwd: Path | None = None,
        expected_source_digest: str | None = None,
        frozen_sources: Mapping[str, Path] | None = None,
        timeout_s: float = 60.0,
    ) -> tuple[d.Obligation, ...]:
        """Claim and acknowledge pending pre-accelerator CPU gates for a study."""
        runtime = self._require_runtime()
        actor = runtime.owner
        settled: list[d.Obligation] = []
        snapshot = runtime.service.status(c.StatusCommand(study_id, "full"), actor)
        if not isinstance(snapshot, d.AuthoritySnapshot):
            raise TypeError("Expected a full AuthoritySnapshot")
        pending = [
            ob for ob in snapshot.obligations
            if ob.study_id == study_id and ob.kind == "blade_verdict"
            and ob.state in {d.ObligationState.PENDING, d.ObligationState.RETRY_WAIT}
        ]
        for target in pending:
            context = target.envelope.context
            digest = target.envelope.input_digest
            is_pack = context.get("blade_id") == "ut1-cpu-guards"
            builder = evidence_builder if is_pack else builtin_inputs
            bundle = self.read_cpu_evidence(digest)
            if is_pack and preflight_argv is not None:
                from looplab.runtime.stage_dag import OutputTree, _project, _read_manifest

                if not context.get("source_ref"):
                    raise ValueError("Missing frozen source snapshot")
                ref = d.ArtifactRef(**context["source_ref"])
                if ref.sha256 != context["source_digest"] or not runtime.artifacts.verify(ref, actor).verified:
                    raise ValueError("Invalid source snapshot")
                tree = OutputTree.from_wire(_read_manifest(runtime.artifacts, actor, ref)["source"])
                policy = self.guard_policy(context.get("applied_config_digest", ""))
                binding = policy.get("param_contract")
                with TemporaryDirectory(prefix="ut1-cpu-") as tmp:
                    work = Path(tmp) / "source"
                    _project(tree, work, runtime.artifacts, actor)
                    sources = {entry.path: work / entry.path for entry in tree.entries if entry.sha256}
                    fingerprint = d.content_digest(sha256_manifest(sources))
                    if (expected_source_digest not in (None, ref.sha256, fingerprint)
                            or frozen_sources and sha256_manifest(frozen_sources) != sha256_manifest(sources)):
                        raise ValueError("CPU preflight checkout differs from the frozen source")
                    _, bundle = run_cpu_preflight(
                        preflight_argv, cwd=work, input_digest=digest, timeout_s=timeout_s,
                        expected_source_digest=fingerprint, frozen_sources=sources, snapshot_digest=ref.sha256,
                        param_contract=ModelParamContract(**binding) if binding else None,
                        require_packing_invariance=policy.get("require_packing_invariance", False),
                        minimum_packing_units=policy.get("minimum_packing_units", 1),
                        cart_cap=policy.get("cart_cap", 32),
                    )
            elif builder is not None:
                bundle = builder(target)
            if bundle is None:
                continue
            if bundle.get("source_digest") != context.get("source_digest"):
                raise ValueError("CPU evidence belongs to another snapshot")
            self.record_cpu_evidence(digest, bundle)
            claimed = runtime.service.next(c.NextCommand(
                study_id, ("blade_verdict",), True, target_obligation_id=target.obligation_id,
            ), actor)
            if not isinstance(claimed, d.CommandReceipt) or claimed.error is not None or not claimed.response:
                break
            obligation: d.Obligation = claimed.response["obligation"]
            payload = {"input_digest": digest}
            acked = runtime.service.ack(
                c.AckCommand(obligation.obligation_id, obligation.claim_rev, "ok", obligation.envelope, payload),
                actor,
            )
            if acked.error is not None:
                raise ProtocolError(acked.error.code, acked.error.message, retryable=acked.error.retryable)
            result = acked.response["obligation"]
            if result.state != d.ObligationState.SATISFIED or not result.receipt or not result.receipt.accepted:
                reason = result.receipt.reason if result.receipt else "No proof"
                raise ProtocolError(ErrorCode.ADMISSION_REFUSED, reason)
            settled.append(result)
        return tuple(settled)

    def submit_experiment(
        self, study_id: str, *, experiment_id: str, attempt_id: str, arm_name: str,
        commands: Mapping[str, Sequence[str]], workspace: Path, eval_contract_id: str = "open",
        accelerator_count: int | None = None, paired_topology: bool = False, preset_scale: str = "pilot",
        control_exp_id: str | None = None, scope_key: str = "default", intervention: str = "",
        timeout_s: float | None = None, idempotency_key: str | None = None,
        profile: str | None = None, param_contract: ModelParamContract | None = None,
        require_packing_invariance: bool = False, resume: Mapping | None = None,
        parent_attempt_ids: tuple[str, ...] = (), card_id: str | None = None,
        estimated_device_hours: float | None = None, **launch_options,
    ) -> d.CommandReceipt:
        """Freeze workspace source, build H200 fit->predict stages, and submit to authority."""
        from looplab.runtime.managed_stage import capture_source_with_git

        if preset_scale not in PRESETS:
            raise ValueError(f"Unknown UT1 preset scale {preset_scale!r}")
        runtime = self._require_runtime()
        stages = stage_plan(commands, count=accelerator_count, timeout_s=timeout_s, paired=paired_topology,
                            profile=profile, **launch_options)
        if profile:
            preset_scale = "full" if LAUNCH_PROFILES[profile].examples == PRESETS["full"] else "pilot"
        if profile == "full_4b_4gpu" and (not param_contract or not param_contract.manifest_sha256
            or set(param_contract.expected_frozen_names) != {"item_bias", "query_bias", "qwen.embed_tokens.weight"}
            or param_contract.expected_trainable_count != 589):
            raise ValueError("Full 4B requires the owner-pinned 3/589 parameter manifest")
        if resume is not None:
            stages = resume_plan(stages, **resume)
        if param_contract is not None or require_packing_invariance:
            policy = {"param_contract": param_contract, "require_packing_invariance": require_packing_invariance,
                      "minimum_packing_units": 1536 if profile == "full_4b_4gpu" else 1}
            stages = self.bind_policy(stages, policy)
        source_ref, provenance = capture_source_with_git(
            workspace.resolve(), runtime.artifacts, runtime.owner, excluded={runtime.state_dir},
        )
        computed_hours = (
            estimated_device_hours if estimated_device_hours is not None
            else sum(stage.resources.accelerator_count * (stage.timeout_s or 0) for stage in stages) / 3600
        )
        payload = c.ExperimentPayload(
            parent_attempt_ids=parent_attempt_ids, git_provenance=provenance, card_id=card_id,
            experiment_id=experiment_id,
            attempt_id=attempt_id,
            arm_name=arm_name,
            eval_contract_id=eval_contract_id,
            source_digest=source_ref.sha256,
            applied_config_digest=d.content_digest(stages),
            stages=stages,
            control_exp_id=control_exp_id,
            intervention=intervention or f"ut1:{preset_scale}:{PRESETS[preset_scale]}",
            scope_key=scope_key,
            estimated_device_hours=computed_hours,
            source_ref=source_ref,
        )
        return runtime.service.submit(
            c.SubmitExperiment(study_id, payload, idempotency_key=idempotency_key),
            runtime.owner,
        )

    def submit_score_only(
        self, study_id: str, *, parent_attempt_id: str, attempt_id: str,
        experiment_id: str, eval_contract_id: str, pin_holder: str = "score-only",
        idempotency_key: str | None = None,
    ) -> tuple[d.CommandReceipt, str]:
        """Pin the settled parent prediction manifest and submit a zero-fit score-only evaluation."""
        runtime = self._require_runtime()
        snapshot = runtime.service.status(c.StatusCommand(study_id, "full"), runtime.owner)
        if not isinstance(snapshot, d.AuthoritySnapshot):
            raise TypeError("Expected a full AuthoritySnapshot")
        predict_stage = next(
            (row for row in snapshot.stages
             if row.attempt_id == parent_attempt_id and row.role == "predict" and row.output_manifest_ref),
            None,
        )
        if predict_stage is None or not predict_stage.output_manifest_ref:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Settled parent attempt has no prediction manifest")
        pin_id = self.pins.pin(
            predict_stage.output_manifest_ref,
            holder=pin_holder,
            reason=f"score-only:{attempt_id}",
        )
        eval_payload = score_only(
            parent_attempt_id, attempt_id, experiment_id, eval_contract_id, predict_stage.output_manifest_ref,
        )
        receipt = runtime.service.submit(
            c.SubmitEval(study_id, eval_payload, idempotency_key=idempotency_key),
            runtime.owner,
        )
        return receipt, pin_id

    def export_s3_release(
        self, destination: str, files: Mapping[str, Path], *,
        upload: Callable[[str, str, Path, str, int], None],
        readback: Callable[[str, str], Mapping],
    ) -> dict[str, str]:
        """Upload frozen files, verify every remote SHA-256/size/version, and return S3 version IDs."""
        runtime = self._require_runtime()
        manifest = sha256_manifest(files)
        for name, meta in manifest.items():
            upload(destination, name, files[name], str(meta["sha256"]), int(meta["size"]))
        approval_digest = d.content_digest((runtime.owner.namespace_id, destination, manifest))
        return verify_s3_release(
            runtime.owner, destination, manifest, approval_digest=approval_digest, readback=readback,
        )
