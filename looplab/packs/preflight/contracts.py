"""Domain-agnostic parameter manifests, causal leak guards, and serving capacity contracts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path

from looplab.protocol import dto as d


@dataclass(frozen=True, slots=True)
class ModelParamContract(d.FrozenDTO):
    profile_id: str
    expected_frozen_names: tuple[str, ...]
    expected_trainable_count: int | None = None
    manifest_sha256: str | None = None
    expected_trainable_names: tuple[str, ...] = ()


def _read_param_groups(
    manifest_path: Path, *,
    frozen_group: str = "FROZEN",
    trainable_groups: Sequence[str] | None = None,
    expected_plan_fp: str | None = None,
) -> tuple[dict[str, tuple[str, ...]], str]:
    digest = sha256()
    data = bytearray()
    with Path(manifest_path).open("rb") as stream:
        while chunk := stream.read(65536):
            if len(data) + len(chunk) > 16 * 1024**2:
                raise ValueError("Parameter manifest exceeds 16 MiB")
            data.extend(chunk)
            digest.update(chunk)
    payload = json.loads(data)
    if not isinstance(payload, Mapping):
        raise ValueError("Parameter manifest must be a JSON object")
    if expected_plan_fp is not None:
        plan_meta = payload.get("plan_meta")
        if not isinstance(plan_meta, Mapping) or plan_meta.get("plan_contract_fp") != expected_plan_fp:
            raise ValueError("Trainer parameter manifest is missing or binds a different plan_meta.plan_contract_fp")
    if "manifest" in payload and isinstance(payload["manifest"], Mapping):
        manifest: Mapping[str, object] = payload["manifest"]
    else:
        manifest = payload
    resolved_frozen_key = frozen_group if frozen_group in manifest else (
        "FROZEN_ALL" if "FROZEN_ALL" in manifest else frozen_group
    )
    if resolved_frozen_key not in manifest:
        raise ValueError(f"Missing frozen parameter group {frozen_group!r}")
    resolved_trainable_keys = (
        tuple(trainable_groups)
        if trainable_groups is not None
        else tuple(k for k in manifest if k != resolved_frozen_key)
    )
    if not resolved_trainable_keys:
        raise ValueError("Parameter manifest requires at least one trainable group")

    def extract_names(group: str) -> tuple[str, ...]:
        if group not in manifest:
            raise ValueError(f"Missing parameter group {group!r}")
        items = manifest[group]
        if isinstance(items, Mapping):
            items = items.get("names", list(items))
        if not isinstance(items, list):
            raise ValueError(f"Invalid parameter group {group!r}")
        return tuple(item.get("name") if isinstance(item, Mapping) else item for item in items)

    all_keys = (resolved_frozen_key, *resolved_trainable_keys)
    groups = {group: extract_names(group) for group in all_keys}
    frozen = groups[resolved_frozen_key]
    trainable = tuple(name for group in resolved_trainable_keys for name in groups[group])
    all_names = frozen + trainable
    if (
        not frozen or not trainable
        or not all(isinstance(n, str) and n for n in all_names)
        or len(set(all_names)) != len(all_names)
    ):
        raise ValueError("Parameter groups must contain distinct, nonempty tensor names")
    return groups, digest.hexdigest()


def param_groups_digest(
    manifest_path: Path, *,
    frozen_group: str = "FROZEN",
    trainable_groups: Sequence[str] | None = None,
    expected_plan_fp: str | None = None,
) -> str:
    """Compute a deterministic digest across frozen and trainable parameter groups."""
    groups, _ = _read_param_groups(
        manifest_path, frozen_group=frozen_group, trainable_groups=trainable_groups, expected_plan_fp=expected_plan_fp,
    )
    return d.content_digest({group: sorted(items) for group, items in groups.items()})


def load_param_contract(
    manifest_path: Path, *,
    profile_id: str | None = None,
    frozen_group: str = "FROZEN",
    trainable_groups: Sequence[str] | None = None,
) -> ModelParamContract:
    """Load a frozen/trainable tensor contract from a JSON parameter manifest."""
    groups, raw_sha256 = _read_param_groups(
        manifest_path, frozen_group=frozen_group, trainable_groups=trainable_groups,
    )
    keys = list(groups)
    frozen = groups[keys[0]]
    trainable = tuple(name for group in keys[1:] for name in groups[group])
    return ModelParamContract(profile_id or Path(manifest_path).stem, frozen, len(trainable), raw_sha256, trainable)


def matches_contract(
    evidence: Mapping[str, object], contract: ModelParamContract, names: set[str], trainable: set[str],
) -> bool:
    """Verify observed frozen and optimizer tensor sets against a predeclared parameter contract."""
    frozen_raw = evidence.get("frozen_tensor_names", ())
    opt_raw = evidence.get("optimizer_tensors", ())
    if (
        not isinstance(frozen_raw, (list, tuple)) or not isinstance(opt_raw, (list, tuple))
        or not names or not trainable
        or not all(isinstance(n, str) and n for n in names | trainable)
        or names & trainable
        or len(names) != len(frozen_raw) or len(trainable) != len(opt_raw)
    ):
        return False
    manifest = evidence.get("param_manifest")
    if not isinstance(manifest, Mapping):
        return False
    if "expected_frozen_names" not in manifest or "expected_trainable_count" not in manifest:
        return False
    raw_frozen = manifest["expected_frozen_names"]
    raw_count = manifest["expected_trainable_count"]
    return (
        len(contract.expected_frozen_names) == len(names)
        and names == set(contract.expected_frozen_names)
        and (not contract.expected_trainable_names or trainable == set(contract.expected_trainable_names))
        and (contract.expected_trainable_count is None or contract.expected_trainable_count == len(trainable))
        and (
            contract.manifest_sha256 is None
            or (
                len(contract.manifest_sha256) == 64
                and not set(contract.manifest_sha256) - set("0123456789abcdef")
                and isinstance(manifest.get("manifest_sha256"), str)
                and manifest.get("manifest_sha256") == contract.manifest_sha256
            )
        )
        and isinstance(raw_frozen, (list, tuple)) and len(raw_frozen) == len(names)
        and all(isinstance(item, str) for item in raw_frozen) and set(raw_frozen) == names
        and type(raw_count) is int and raw_count == len(trainable)
    )


def train_eval_contract_parity(
    train: Mapping[str, object], evaluation: Mapping[str, object], *,
    required_keys: Sequence[str] = (
        "event_order", "max_input_length", "max_output_length", "readout", "vocabulary", "preprocessor", "cohort",
    ),
) -> bool:
    """Verify that training and scoring pipelines share identical preprocessing and length contracts."""
    if not isinstance(train, Mapping) or not isinstance(evaluation, Mapping):
        return False
    keys = list(required_keys)
    if ("latency_host" in train or "latency_host" in evaluation) and "latency_host" not in keys:
        keys.append("latency_host")
    return all(
        (
            type(train.get(key)) is int and int(train[key]) > 0
            if key.endswith("_length")
            else isinstance(train.get(key), str) and bool(str(train[key]).strip())
        )
        and type(train[key]) is type(evaluation.get(key))
        and train[key] == evaluation[key]
        for key in keys
    )


def _number(value: object) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def packing_invariance(row: Mapping[str, object], *, minimum: int = 1) -> bool:
    """Verify that packed sequence batches prevent cross-sample attention leakage."""
    if not isinstance(row, Mapping):
        return False
    graph = row.get("isolated_diff")
    logits = row.get("max_logit_diff")
    return (
        type(row.get("units_checked")) is int and int(row["units_checked"]) >= minimum > 0
        and type(row.get("new_reach")) is int and row["new_reach"] == 0
        and (
            (type(graph) is int and graph == 0)
            if "isolated_diff" in row
            else (_number(logits) and logits == 0 and row.get("top_k_match") is True)
        )
    )


def causal_cpu_gate(rows: Sequence[Mapping[str, object]], required_cases: frozenset[str]) -> bool:
    """Verify causal invariance: mutating post-cutoff future events must not alter prefix features or outputs."""
    if not required_cases or {row.get("case") for row in rows} != required_cases or len(rows) != len(required_cases):
        return False
    for row in rows:
        try:
            cutoff = row["cutoff"]
            events = row["features"]
            if not events or not isinstance(events, Sequence):
                return False
            if not all(
                isinstance(feature, Mapping)
                and feature["event_time"] <= cutoff
                and feature["available_time"] <= cutoff
                and feature["scope"] == "allowed"
                and feature["target_derived"] is False
                for feature in events
            ):
                return False
            baseline = row["baseline"]
            if (
                not isinstance(baseline, Mapping)
                or baseline != row["future_mutated"]
                or row["input_before"] == row["input_after"]
                or not all(
                    isinstance(baseline.get(key), str) and baseline[key]
                    for key in ("features", "candidates", "order", "prediction")
                )
            ):
                return False
        except (KeyError, TypeError):
            return False
    return True


def open_loop_capacity_gate(
    evidence: Mapping[str, object], *, max_p95_ms: float | None = None,
    min_canary_hours: float = 24.0, min_canary_requests: int = 10_000,
) -> d.AcceptanceReceipt:
    """Evaluate open-loop serving latency, canary duration, and quantization parity."""
    hours, requests, latency = (evidence.get(k) for k in ("canary_duration_hours", "canary_requests", "p95_ms"))
    checks = {
        name: evidence.get(name) is True
        for name in ("response_length_matched", "physical_n_minus_1_tested", "cold_cache_recovery_ok")
    }
    checks.update(
        arrival_mode=evidence.get("arrival_mode") == "open_loop",
        no_extrapolation=not evidence.get("linear_extrapolation"),
        semantic_parity_ok=(
            str(evidence.get("quantization")).lower() != "fp8" or evidence.get("semantic_parity_ok") is True
        ),
        canary_duration_hours=_number(hours) and float(hours) >= min_canary_hours > 0,
        canary_requests=type(requests) is int and int(requests) >= min_canary_requests > 0,
        p95_ms=max_p95_ms is None or (_number(latency) and 0 < float(latency) <= max_p95_ms),
    )
    try:
        return d.AcceptanceReceipt(all(checks.values()), d.content_digest(evidence), payload=checks)
    except (TypeError, ValueError):
        return d.AcceptanceReceipt(False, reason="Invalid capacity evidence", payload=checks)
