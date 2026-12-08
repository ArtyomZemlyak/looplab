"""CPU admission, managed stage plans, checkpoint validation and durable export."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import file_digest
import json
from math import isfinite
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from looplab.protocol import dto as d
from looplab.protocol.commands import EvalPayload

PRESETS = {"pilot": 700_000, "full": 7_000_000}
OPEN_CUTS = ("MB3X:a0", "MB3X:b1", "MB3X:full", "Dated-5k", "Live-Cart:10021",
             "Live-Cart:5060", "Query-OOT", "val_explore")
PROTECTED_CUTS = {"val_confirm": ("val_confirm",), "NEW19": ("NEW19", "query-992k", "zero-prefix-575k")}


def h200(count: int, *, paired: bool = False) -> d.ResourceSpec:
    if type(count) is not int or count not in {2, 4} or paired and count != 4:
        raise ValueError("Request a pair, one four-rank gang, or two atomic pairs")
    return d.ResourceSpec(
        cpu_cores=8 if count == 2 else 16, ram_mib=32768 * count, accelerator_vendor="nvidia",
        accelerator_model="H200", accelerator_count=count, accelerator_memory_mib=100 * 1024,
        gang=2 if paired else count, topology="2+2" if paired else None, exclusive=count == 4,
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


def cpu_guards(evidence: Mapping) -> d.AcceptanceReceipt:
    """Evaluate the bound CPU run's measured traces. Missing coverage holds admission."""
    try:
        frozen = evidence["frozen_steps"]
        ranks = sorted(evidence["gloo_ranks"], key=lambda row: row["rank"])
        names = set(evidence["frozen_tensor_names"])
        trainable = set(evidence["optimizer_tensors"])
        carts, bans = evidence["cart_cases"], evidence["banned_cases"]
        gates = {
            "step_0": bool(evidence["step_0"]["examples"]) and evidence["step_0"]["input_parity"] is True
                      and type(evidence["step_0"]["max_abs"]) in (int, float)
                      and evidence["step_0"]["max_abs"] == 0.0,
            "gloo_ddp": [row["rank"] for row in ranks] == [0, 1] and evidence["ddp_backend"] == "gloo"
                        and all(row["samples"] and row["exit"] == 0 for row in ranks)
                        and set(ranks[0]["samples"]).isdisjoint(ranks[1]["samples"])
                        and bool(ranks[0]["gradient_digest"] and ranks[0]["weights_digest"])
                        and all(ranks[0][key] == ranks[1][key] for key in ("gradient_digest", "weights_digest")),
            "zero_leak": bool(carts) and all(row["before_size"] > 32 and row["after_size"] <= 32
                                           and row["future_hits"] == row["truncated_hits"] == 0 for row in carts)
                         and bool(bans) and all(row["eligible"] > 0 and not set(row["top5"]) & set(row["banned"])
                                                and len(set(row["top5"])) == len(row["top5"])
                                                == min(5, row["eligible"]) for row in bans),
            "bitwise_frozen": len(names) == 465 and len(frozen) == 4 and set(frozen[0]) == names
                              and all(isinstance(value, str) and len(value) == 64
                                      and not set(value) - set("0123456789abcdef") for value in frozen[0].values())
                              and all(step == frozen[0] for step in frozen)
                              and bool(trainable) and not names & trainable and not evidence["frozen_gradients"]
                              and not evidence["shared_storage"],
            "data_leak": causal_cpu_gate(evidence["causal_cases"], frozenset({
                "late_event", "future_label", "future_catalog", "future_join", "test_popularity", "gt_filter",
            })),
            "disjoint_heads": evidence["composition_case"] is True and not evidence["head_intersections"],
        }
    except (KeyError, TypeError, IndexError, ValueError):
        return d.AcceptanceReceipt(False, reason="Guard evidence missing or malformed")
    return d.AcceptanceReceipt(all(gates.values()), d.content_digest(evidence),
                               reason="" if all(gates.values()) else "Mandatory CPU guard failed", payload=gates)


def run_cpu_preflight(
    argv: Sequence[str], *, cwd: Path, input_digest: str, timeout_s: float,
    expected_source_digest: str, frozen_sources: Mapping[str, Path],
) -> tuple[d.AcceptanceReceipt, Mapping]:
    """Run the pinned ML checkout's CPU guard driver and require a bound evidence file."""
    if (not argv or not isfinite(timeout_s) or timeout_s <= 0 or len(input_digest) != 64
        or d.content_digest(sha256_manifest(frozen_sources)) != expected_source_digest):
        raise ValueError("CPU preflight requires exact inputs, source and a finite time budget")
    env = {name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL", "TZ") if name in os.environ}
    with TemporaryDirectory(prefix="looplab-ut1-preflight-") as directory:
        output = Path(directory) / "evidence.json"
        subprocess.run(
            list(argv), cwd=cwd, timeout=timeout_s, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**env, "CUDA_VISIBLE_DEVICES": "", "LOOPLAB_INPUT_DIGEST": input_digest,
                 "LOOPLAB_PREFLIGHT_EVIDENCE": str(output), "LOOPLAB_SOURCE_DIGEST": expected_source_digest},
        )
        with output.open("rb") as stream:
            raw = stream.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("The CPU evidence exceeds its transport budget")
        bundle = json.loads(raw)
    if (not isinstance(bundle, Mapping) or bundle.get("input_digest") != input_digest
        or bundle.get("source_digest") != expected_source_digest
        or d.content_digest(sha256_manifest(frozen_sources)) != expected_source_digest):
        raise ValueError("CPU evidence did not bind the frozen source and stage inputs")
    return cpu_guards(bundle), bundle


def stage_plan(commands: Mapping[str, Sequence[str]], *, count: int, timeout_s: float) -> tuple[d.StageSpec, ...]:
    """Freeze real launcher argv. Gates run ahead of this fit plan before admission."""
    if not isfinite(timeout_s) or timeout_s <= 0 or any(not commands.get(role) for role in ("fit", "predict")):
        raise ValueError("The plan requires fit and prediction commands and a bounded deadline")
    return (
        d.StageSpec("fit", role="fit", argv=tuple(commands["fit"]), resources=h200(count),
                    timeout_s=timeout_s, outputs={"model": "model.pt", "fullstate": "fullstate"}),
        d.StageSpec("predict", needs=("fit",), role="predict", argv=tuple(commands["predict"]), resources=h200(count),
                    timeout_s=timeout_s, inputs={"model": "stage:fit/model"}, outputs={"predictions": "predictions"}),
    )


def score_only(
    parent_id: str, attempt_id: str, experiment_id: str, contract_id: str, predictions_ref: str,
) -> EvalPayload:
    if len(predictions_ref) != 64 or set(predictions_ref) - set("0123456789abcdef"):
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
    if not previous_terminal or any(key not in previous or previous[key] != restored.get(key) for key in names):
        raise ValueError("Fullstate restore diverged or the prior attempt still holds custody")
    if (type(previous["next_update"]) is not int or previous["next_update"] < 1
        or previous["world_size"] not in {2, 4} or set(previous["rng_by_rank"]) != set(
            map(str, range(previous["world_size"]))
        ) or not previous.get("dry_run_passed") or restored.get("dry_run_passed") is not True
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
        result[key] = d.to_wire(ci)
    return result


def resume_plan(
    stages: tuple[d.StageSpec, ...], previous: Mapping, restored: Mapping, *,
    checkpoint_files: Mapping[str, Path], previous_terminal: bool, resume_argv: tuple[str, ...],
) -> tuple[d.StageSpec, ...]:
    """Build the continuation command with the validated next update and frozen checkpoint identity."""
    next_update = validate_resume(previous, restored, checkpoint_files=checkpoint_files,
                                  previous_terminal=previous_terminal)
    if sum(stage.role == "fit" for stage in stages) != 1 or not resume_argv:
        raise ValueError("A continuation needs one fit stage and explicit restore argv")
    return tuple(replace(stage, argv=(*resume_argv, "--next-update", str(next_update)),
                         cache="disabled", checkpoint={"next_update": next_update,
                                                       "manifest": d.content_digest(previous["files"])})
                 if stage.role == "fit" else stage for stage in stages)
