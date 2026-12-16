"""Owner-selected parameter manifests and measured admission conditions."""

from collections.abc import Mapping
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


ALL_PARAM_GROUPS = ("FROZEN_ALL", "SHARED", "REC_SHARED", "IC_HEAD", "NB_HEAD", "QUERY_HEAD")


def _read_param_groups(
    manifest_path: Path, *, expected_plan_fp: str | None = None,
) -> tuple[dict[str, tuple[str, ...]], str]:
    digest = sha256()
    data = bytearray()
    with manifest_path.open("rb") as stream:
        while chunk := stream.read(65536):
            if len(data) + len(chunk) > 16 * 1024**2:
                raise ValueError("Parameter manifest exceeds 16 MiB")
            data.extend(chunk)
            digest.update(chunk)
    payload = json.loads(data)
    if not isinstance(payload, Mapping):
        raise ValueError("Parameter manifest must be a JSON object")
    if "manifest" in payload:
        if not isinstance(payload["manifest"], Mapping) or any(group in payload for group in ALL_PARAM_GROUPS):
            raise ValueError("Invalid nested parameter manifest")
        if expected_plan_fp is not None and "plan_meta" in payload:
            plan_meta = payload["plan_meta"]
            if not isinstance(plan_meta, Mapping) or plan_meta.get("plan_contract_fp") != expected_plan_fp:
                raise ValueError("Trainer parameter manifest binds a different SoA plan")
        manifest = payload["manifest"]
    else:
        manifest = payload

    def names(group: str) -> tuple[str, ...]:
        if group not in manifest:
            raise ValueError(f"Missing parameter group {group!r}")
        items = manifest[group]
        if isinstance(items, dict):
            items = items.get("names", list(items))
        if not isinstance(items, list):
            raise ValueError("Invalid parameter group")
        return tuple(item.get("name") if isinstance(item, dict) else item for item in items)

    groups = {group: names(group) for group in ALL_PARAM_GROUPS}
    frozen = groups["FROZEN_ALL"]
    trainable = tuple(name for group in ALL_PARAM_GROUPS[1:] for name in groups[group])
    all_names = frozen + trainable
    if (not frozen or not trainable or not all(isinstance(n, str) and n for n in all_names)
        or len(set(all_names)) != len(all_names)):
        raise ValueError("Parameter groups must contain distinct, nonempty tensor names")
    return groups, digest.hexdigest()


def param_groups_digest(manifest_path: Path, *, expected_plan_fp: str | None = None) -> str:
    groups, _ = _read_param_groups(manifest_path, expected_plan_fp=expected_plan_fp)
    return d.content_digest({group: sorted(items) for group, items in groups.items()})


def load_param_contract(manifest_path: Path, *, profile_id: str | None = None) -> ModelParamContract:
    groups, raw_sha256 = _read_param_groups(manifest_path)
    frozen = groups["FROZEN_ALL"]
    trainable = tuple(name for group in ALL_PARAM_GROUPS[1:] for name in groups[group])
    return ModelParamContract(profile_id or manifest_path.stem, frozen, len(trainable), raw_sha256, trainable)


def matches_contract(evidence: Mapping, contract: ModelParamContract | None, names: set, trainable: set) -> bool:
    if (not names or not trainable or not all(isinstance(n, str) and n for n in names | trainable)
        or len(names) != len(evidence["frozen_tensor_names"]) or len(trainable) != len(evidence["optimizer_tensors"])):
        return False
    if contract is None:
        return len(names) == 465 and "param_manifest" not in evidence
    manifest = evidence.get("param_manifest", {})
    if not isinstance(manifest, Mapping):
        return False
    raw_frozen = manifest.get("expected_frozen_names", tuple(names))
    raw_count = manifest.get("expected_trainable_count", len(trainable))
    return (
        len(contract.expected_frozen_names) == len(names)
        and names == set(contract.expected_frozen_names)
        and (not contract.expected_trainable_names or trainable == set(contract.expected_trainable_names))
        and (contract.expected_trainable_count is None or contract.expected_trainable_count == len(trainable))
        and (contract.manifest_sha256 is None or (
            len(contract.manifest_sha256) == 64 and not set(contract.manifest_sha256) - set("0123456789abcdef")
            and manifest.get("manifest_sha256") == contract.manifest_sha256))
        and isinstance(raw_frozen, (list, tuple)) and len(raw_frozen) == len(names)
        and all(isinstance(item, str) for item in raw_frozen) and set(raw_frozen) == names
        and type(raw_count) is int and raw_count == len(trainable)
    )


def train_eval_contract_parity(train: Mapping, evaluation: Mapping) -> bool:
    """Compare the serving assumptions of training and scoring on their shared evaluation cohort."""
    common = ("event_order", "max_input_length", "max_output_length", "readout", "vocabulary",
              "preprocessor", "cohort")
    if not isinstance(train, Mapping) or not isinstance(evaluation, Mapping):
        return False
    if "latency_host" in train or "latency_host" in evaluation:
        common += ("latency_host",)
    return all(
        (type(train.get(key)) is int and train[key] > 0 if key.endswith("_length")
         else isinstance(train.get(key), str) and bool(train[key].strip()))
        and type(train[key]) is type(evaluation.get(key)) and train[key] == evaluation[key]
        for key in common
    )


def _number(value: object) -> bool:
    return type(value) is int or type(value) is float and isfinite(value)


def packing_invariance(row: Mapping, *, minimum: int = 1) -> bool:
    if not isinstance(row, Mapping):
        return False
    graph = row.get("isolated_diff")
    logits = row.get("max_logit_diff")
    return (type(row.get("units_checked")) is int and row["units_checked"] >= minimum > 0
            and type(row.get("new_reach")) is int and row["new_reach"] == 0
            and ((type(graph) is int and graph == 0) if "isolated_diff" in row
                 else _number(logits) and logits == 0 and row.get("top_k_match") is True))


def open_loop_capacity_gate(
    evidence: Mapping, *, max_p95_ms: float | None = None,
    min_canary_hours: float = 24.0, min_canary_requests: int = 10_000,
) -> d.AcceptanceReceipt:
    hours, requests, latency = (evidence.get(k) for k in ("canary_duration_hours", "canary_requests", "p95_ms"))
    checks = {name: evidence.get(name) is True for name in (
        "response_length_matched", "physical_n_minus_1_tested", "cold_cache_recovery_ok",
    )}
    checks.update(
        arrival_mode=evidence.get("arrival_mode") == "open_loop",
        no_extrapolation=not evidence.get("linear_extrapolation"),
        semantic_parity_ok=(str(evidence.get("quantization")).lower() != "fp8"
                            or evidence.get("semantic_parity_ok") is True),
        canary_duration_hours=_number(hours) and hours >= min_canary_hours > 0,
        canary_requests=type(requests) is int and requests >= min_canary_requests > 0,
        p95_ms=max_p95_ms is None or (_number(latency) and 0 < latency <= max_p95_ms),
    )
    try:
        return d.AcceptanceReceipt(all(checks.values()), d.content_digest(evidence), payload=checks)
    except (TypeError, ValueError):
        return d.AcceptanceReceipt(False, reason="Invalid capacity evidence", payload=checks)
