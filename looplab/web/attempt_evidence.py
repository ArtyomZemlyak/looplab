"""Read attempt evidence from attached artifacts and the local runner's custody."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping
import json
from math import isfinite
from pathlib import Path, PurePosixPath
from string import hexdigits
from typing import TYPE_CHECKING, BinaryIO, TypeGuard

from looplab.adapters.artifacts.local_cas import open_regular
from looplab.protocol import dto as d
from looplab.protocol.errors import ProtocolError

if TYPE_CHECKING:
    from looplab.core.ports import ArtifactStore, ComputeBackend
    from looplab.core.service import KernelService

_LOG_BYTES = 16_384
_MANIFEST_BYTES = 65_536


def _digest(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and len(value) == 64 and all(char in hexdigits for char in value)


def _tail(source: BinaryIO, size: int) -> dict[str, object]:
    source.seek(max(0, size - _LOG_BYTES))
    return {"text": source.read(_LOG_BYTES).decode("utf-8", "replace"), "truncated": size > _LOG_BYTES}


def _local_log(compute: ComputeBackend | None, stage: d.StageRun) -> dict[str, object] | None:
    # The built-in runner owns the custody directory. Stage JSON never supplies a log path.
    directory = getattr(getattr(compute, "_custody", None), "path", None)
    if not isinstance(directory, Path):
        return None
    try:
        with open_regular(directory / (d.content_digest(stage.invocation_key) + ".log")) as source:
            size = source.seek(0, 2)
            return {"stage_id": stage.stage_id, "run_no": stage.run_no, "stream": "combined", **_tail(source, size)}
    except OSError:
        return None


def _manifest(store: ArtifactStore, ref: d.ArtifactRef, actor: d.AccessContext) -> dict:
    with store.open(ref, None, actor) as source:
        raw = source.read(_MANIFEST_BYTES + 1)
    if len(raw) > _MANIFEST_BYTES:
        return {}
    try:
        row = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return row if isinstance(row, dict) else {}


def _stage_files(
    store: ArtifactStore, stage: d.StageRun, actor: d.AccessContext,
) -> Iterator[tuple[d.ArtifactRef, str]]:
    from looplab.runtime.stage_dag import OutputTree

    if not _digest(stage.output_manifest_ref):
        return
    try:
        row = _manifest(store, d.ArtifactRef(stage.output_manifest_ref), actor)
        outputs = row.get("outputs")
        has_ids = "stage_id" in row or "attempt_id" in row
        if has_ids and (row.get("stage_id") != stage.stage_id
                        or row.get("attempt_id") != (stage.reused_from_attempt or stage.attempt_id)):
            return
        if (not has_ids or ("invocation" in row and not stage.reused_from_attempt)) and (
            not stage.invocation_key or row.get("invocation") != stage.invocation_key
        ):
            return
        if not isinstance(outputs, Mapping):
            return
        for label, output in outputs.items():
            name = stage.spec.outputs.get(label, label) if stage.spec else label
            for entry in OutputTree.from_wire(output).entries:
                if entry.sha256 is not None:
                    yield d.ArtifactRef(entry.sha256), str(name) if entry.path == "." else entry.path
    except (OSError, KeyError, TypeError, ProtocolError):
        return


def _cohorts(
    store: ArtifactStore, ref: d.ArtifactRef, actor: d.AccessContext,
    attempt: d.Attempt, contract: d.EvalContract,
) -> list[dict]:
    from looplab.adapters.artifacts.parquet_store import ParquetStore

    table = ParquetStore(store).read_registered_per_query(
        ref, release_id=contract.release_id, scorer_closure_sha256=contract.closure_sha256,
        attempt_id=attempt.attempt_id, access=actor,
    )
    totals = defaultdict(lambda: [0, 0, 0.0, 0.0, 0.0, 0.0])
    for record in table.to_pylist():
        total = totals[record["cohort"], record["metric_name"]]
        total[0] += 1
        if record["eligible"]:
            weight, baseline = record["weight"], record["baseline_value"]
            total[1] += 1
            total[2] += weight
            total[3] += weight * record["value"]
            if baseline is not None:
                total[4] += weight
                total[5] += weight * baseline
    return [
        {"cohort": cohort, "metric": metric, "rows": count, "eligible_rows": eligible, "weight": weight,
         "mean": total / weight if weight else None, "baseline_mean": base_total / base_weight if base_weight else None,
         "artifact": ref.sha256}
        for (cohort, metric), (count, eligible, weight, total, base_weight, base_total) in sorted(totals.items())
        if all(isfinite(value) for value in (weight, total, base_weight, base_total))
    ]


def _attempt_diff(
    full: d.AuthoritySnapshot, attempt: d.Attempt, experiment: d.Experiment | None,
) -> dict[str, object]:
    """Describe the source and configuration changes from the recorded comparison attempt."""
    parent = next((row for row in full.attempts if row.attempt_id == attempt.parent_attempt_id), None)
    reference = parent
    if reference is None and experiment is not None and experiment.control_exp_id:
        reference = next((row for row in full.attempts if row.experiment_id == experiment.control_exp_id
                          and row.measurement_validity in {d.MeasurementValidity.VALID_OBSERVED,
                                                           d.MeasurementValidity.VALID_PROTECTED}), None)
    return {
        "against_attempt": reference.attempt_id if reference else None,
        "source": {"before": reference.source_digest if reference else None, "after": attempt.source_digest},
        "config": {"before": reference.applied_config_digest if reference else None,
                   "after": attempt.applied_config_digest},
        "intervention": experiment.intervention if experiment else "",
    }


def _observation_names(
    store: ArtifactStore, attached: Mapping[str, d.ArtifactRef], actor: d.AccessContext,
) -> dict[str, str]:
    """Read display names for attached artifacts from wrapped or adopted observations."""
    named: dict[str, str] = {}
    for ref in attached.values():
        try:
            meta = store.stat(ref, actor)
            if meta is None or meta.media_type != "application/json" or meta.size_bytes > _MANIFEST_BYTES:
                continue
            manifest = _manifest(store, ref, actor)
            if manifest.get("provenance_level") not in {"UNMANAGED_ADOPTED", "WRAPPED_OBSERVED"}:
                continue
            files = manifest.get("artifacts")
            if isinstance(files, Mapping):
                for name, value in files.items():
                    digest = value.get("sha256") if isinstance(value, Mapping) else None
                    if _digest(digest) and digest in attached:
                        named[digest] = name
        except (OSError, KeyError, ProtocolError):
            continue
    return named


def read_evidence(
    service: KernelService, full: d.AuthoritySnapshot, attempt: d.Attempt, experiment: d.Experiment | None,
    stages: list[d.StageRun], actor: d.AccessContext,
) -> dict[str, object]:
    """Read comparison metadata and any logs and cohort evidence the actor may access."""
    diff = _attempt_diff(full, attempt, experiment)
    if actor.role != "owner" and "read:attempt_evidence" not in actor.capabilities:
        return {"diff": diff, "logs": [], "cohorts": [], "cohort_status": "unavailable"}

    logs = [log for stage in stages if (log := _local_log(service.compute, stage))]
    cohort_rows = {}
    invalid_cohorts = False
    store = service.artifacts
    if store is None:
        return {"diff": diff, "logs": logs, "cohorts": [], "cohort_status": "unavailable"}

    attached = {ref.sha256: ref for ref in attempt.artifact_refs}
    named = {}
    if attempt.provenance_level in {d.ExecutionProvenance.UNMANAGED_ADOPTED, d.ExecutionProvenance.WRAPPED_OBSERVED}:
        named = _observation_names(store, attached, actor)
    stage_files = [(ref, name, stage) for stage in stages for ref, name in _stage_files(store, stage, actor)]
    stage_refs = {ref for ref, _, _ in stage_files}
    refs = [*stage_files, *((ref, named.get(ref.sha256, ""), None) for ref in attached.values()
                            if ref not in stage_refs)]
    contract = experiment.eval_contract if experiment else None
    for ref, name, stage in refs:
        try:
            meta = store.stat(ref, actor)
            if meta is None:
                continue
            filename = PurePosixPath(str(meta.metadata.get("name", name))).name
            kind = meta.metadata.get("kind")
            if filename in {"stdout.log", "stderr.log"} or kind == "stage_log":
                with store.open(ref, None, actor) as source:
                    logs.append({"stage_id": stage.stage_id if stage else None, "name": filename, "artifact": ref,
                                 **_tail(source, meta.size_bytes)})
            elif (filename.endswith((".diff", ".patch")) or kind == "source_diff"
                  or meta.media_type in {"text/x-diff", "text/x-patch"}):
                with store.open(ref, None, actor) as source:
                    raw = source.read(_LOG_BYTES + 1)
                diff.update(patch=raw[:_LOG_BYTES].decode("utf-8", "replace"), artifact=ref,
                            truncated=len(raw) > _LOG_BYTES)
            else:
                if contract is None or meta.size_bytes > _MANIFEST_BYTES or meta.media_type != "application/json":
                    continue
                if _manifest(store, ref, actor).get("kind") != "per_query":
                    continue
                try:
                    from pyarrow import ArrowException

                    for row in _cohorts(store, ref, actor, attempt, contract):
                        cohort_rows[row["artifact"], row["cohort"], row["metric"]] = row
                except (OSError, ValueError, TypeError, KeyError, ProtocolError, ArrowException):
                    invalid_cohorts = True
        except (OSError, KeyError, ImportError, ProtocolError):
            continue
    return {"diff": diff, "logs": logs, "cohorts": list(cohort_rows.values()),
            "cohort_status": "invalid" if invalid_cohorts else "available" if cohort_rows else "empty"}
