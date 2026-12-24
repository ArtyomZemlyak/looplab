"""Private, content-addressed workspaces for the native stage consumer."""

from __future__ import annotations

from dataclasses import replace
from collections.abc import Callable, Mapping
import errno
import json
from math import isfinite
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from looplab.core.ports import ArtifactStore
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.project_config import LoadedEvaluator, compute_closure_digest
from looplab.runtime.receipts import (
    MAX_OUTPUT_RECEIPT_BYTES, OUTPUT_RECEIPT_SCHEMA_ID, validate_output_receipt,
)
from looplab.runtime.stage_dag import (
    OutputTree, _capture, _capture_outputs, _project, _put_json, _read_manifest, _verify_tree,
)
from looplab.runtime.workspace import contained_path, relative_path, snapshot_workspace


def capture_source(
    source: Path, store: ArtifactStore, access: d.AccessContext, *, excluded: set[Path],
) -> d.ArtifactRef:
    return capture_source_with_git(source, store, access, excluded=excluded)[0]


def capture_source_with_git(
    source: Path, store: ArtifactStore, access: d.AccessContext, *, excluded: set[Path],
) -> tuple[d.ArtifactRef, dict]:
    """Freeze bytes and return the Git diagnostics collected during that same snapshot."""
    with TemporaryDirectory(prefix="looplab-source-") as directory:
        tree = Path(directory) / "source"
        snapshot = snapshot_workspace(source, tree, excluded=frozenset(excluded))
        ref = _put_json(store, access, {"source": _capture(tree, store, access)})
        return ref, {"git_head_sha": snapshot.git_head_sha, "git_branch": snapshot.git_branch,
                     "git_dirty": snapshot.git_dirty}


class ManagedStageFiles:
    def __init__(
        self, root: Path, store: ArtifactStore, *, max_output_bytes: int = 512 * 1024**2,
        open_evaluators: Mapping[str, tuple[str, ...]] | None = None,
        open_evaluator_specs: Mapping[str, LoadedEvaluator] | None = None,
        protected_execution: Callable[[d.Attempt, tuple[d.StageSpec, ...], d.AccessContext], None] | None = None,
    ) -> None:
        if type(max_output_bytes) is not int or max_output_bytes < 1:
            raise ValueError("Invalid stage output limit")
        self.validate_outputs: Callable | None = None
        self.max_output_bytes = max_output_bytes
        self.root = root
        self.store = store
        self._protected_execution = protected_execution
        self.open_evaluator_specs = dict(open_evaluator_specs or {})
        self.open_evaluators = dict(open_evaluators or {})
        for ref, eval_spec in self.open_evaluator_specs.items():
            self.open_evaluators.setdefault(ref, eval_spec.argv)

    def _tree(self, ref: d.ArtifactRef, access: d.AccessContext) -> OutputTree:
        row = _read_manifest(self.store, access, ref)
        if "source" not in row:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Missing source tree in the snapshot")
        tree = OutputTree.from_wire(row["source"])
        if not tree.is_directory or any(".git" in relative_path(entry.path).parts for entry in tree.entries):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid source-tree boundary")
        return tree

    def verify_fidelity(self, attempt: d.Attempt, stage: d.StageRun, access: d.AccessContext) -> d.JSONMap:
        """Check exact parity of two declared files in a settled, managed preflight."""
        sha = attempt.git_provenance.get("git_head_sha")
        if (attempt.attempt_kind != "experiment" or attempt.state != d.AttemptState.SUCCEEDED
                or not attempt.source_ref or attempt.source_ref.sha256 != attempt.source_digest
                or attempt.git_provenance.get("git_dirty") is not False
                or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha)
                or stage.role != "preflight" or stage.state != d.StageState.SUCCEEDED
                or not stage.execution_fence or not stage.output_manifest_ref or not stage.spec
                or not {"reference", "candidate"} <= stage.spec.outputs.keys()
                or Path(stage.spec.outputs["reference"]) == Path(stage.spec.outputs["candidate"])):
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Expected a settled preflight on a clean Git snapshot")
        ref = d.ArtifactRef(stage.output_manifest_ref)
        try:
            if ref not in attempt.artifact_refs or not self.store.verify(ref, access).verified:
                raise ValueError("Unverified output manifest")
            _verify_tree(self._tree(attempt.source_ref, access), self.store, access)
            manifest = _read_manifest(self.store, access, ref)
            if (manifest["attempt_id"], manifest["stage_id"], manifest["invocation"]) != (
                attempt.attempt_id, stage.stage_id, stage.invocation_key,
            ):
                raise ValueError("Unrelated output manifest")
            reference, candidate = (
                OutputTree.from_wire(manifest["outputs"][name]) for name in ("reference", "candidate")
            )
            if reference.is_directory or len(reference.entries) != 1 or reference != candidate:
                raise ValueError("Preflight files differ")
            _verify_tree(reference, self.store, access)
            digest = reference.entries[0].sha256
            if not digest:
                raise ValueError("Missing file digest")
            with self.store.open(d.ArtifactRef(digest), None, access) as stream:
                if not stream.read(1):
                    raise ValueError("Empty comparison")
        except (OSError, KeyError, TypeError, ValueError, ProtocolError) as error:
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Missing or unequal fidelity outputs") from error
        return {"attempt_id": attempt.attempt_id, "git_head_sha": sha, "source_digest": attempt.source_digest,
                "manifest": ref.sha256, "output_digest": digest, "status": "EXACT_MATCH"}

    def validate(self, attempt: d.Attempt, stages: tuple[d.StageSpec, ...], access: d.AccessContext) -> None:
        # The default local process backend has no separate scorer principal.
        scores = tuple(stage for stage in stages if stage.role == "score")
        if scores and not all(stage.evaluator_ref in self.open_evaluators for stage in scores):
            if self._protected_execution is None:
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "No protected scorer is configured")
            self._protected_execution(attempt, stages, access)
        if attempt.source_ref is None:
            return  # Compatibility with existing API clients supplying native commands.
        if (attempt.source_digest != attempt.source_ref.sha256
                or attempt.applied_config_digest != d.content_digest(stages)):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "The snapshot or stage configuration digest differs")
        try:
            _verify_tree(self._tree(attempt.source_ref, access), self.store, access)
        except (OSError, ValueError) as error:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Source snapshot is unavailable or corrupt") from error
        for stage in stages:
            relative_path(stage.cwd)
            for path in stage.outputs.values():
                relative_path(path)

    @staticmethod
    def _input_env_vars(inputs: Mapping[str, str]) -> dict[str, str]:
        env_vars: dict[str, str] = {}
        for label, path_str in inputs.items():
            clean = re.sub(r"[^A-Za-z0-9]+", "_", label).upper().strip("_")
            if clean:
                env_vars[f"LOOPLAB_INPUT_{clean}"] = path_str
        return env_vars

    def _resolve_stage_binding(
        self, snapshot: d.AuthoritySnapshot, stage: d.StageRun, binding: str, access: d.AccessContext,
    ) -> OutputTree | None:
        """Resolve a stage:<producer>/<output> input, supporting REUSED and optional producers."""
        producer_id, _, output = binding.removeprefix("stage:").partition("/")
        if stage.spec is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage input requires a declared dependency")
        attempt_specs = {
            row.stage_id: row.spec
            for row in snapshot.stages
            if row.attempt_id == stage.attempt_id and row.spec is not None
        }
        ancestors: set[str] = set()
        stack = list(stage.spec.needs)
        while stack:
            cur = stack.pop()
            if cur not in ancestors:
                ancestors.add(cur)
                if cur in attempt_specs:
                    stack.extend(attempt_specs[cur].needs)
        if producer_id not in ancestors:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage input requires a declared dependency")
        candidates = [
            row for row in snapshot.stages
            if row.attempt_id == stage.attempt_id and row.stage_id == producer_id
        ]
        if not candidates:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage input requires a verified dependency")
        producer = max(candidates, key=lambda row: row.run_no)
        if not producer.output_manifest_ref:
            if producer.spec is not None and producer.spec.optional and producer.state not in {
                d.StageState.SUCCEEDED, d.StageState.REUSED,
            }:
                return None
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage input requires a verified dependency")
        manifest = _read_manifest(self.store, access, d.ArtifactRef(producer.output_manifest_ref))
        invocation_ok = manifest.get("invocation") == producer.invocation_key
        if not invocation_ok and producer.state == d.StageState.REUSED and producer.reused_from_attempt:
            invocation_ok = (
                manifest.get("attempt_id") == producer.reused_from_attempt
                and manifest.get("stage_id") == producer.stage_id
            )
        if not invocation_ok or output not in manifest.get("outputs", {}):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage output is missing from its producer")
        return OutputTree.from_wire(manifest["outputs"][output])

    def prepare(
        self, snapshot: d.AuthoritySnapshot, stage: d.StageRun, access: d.AccessContext,
    ) -> tuple[Path, dict[str, str]] | None:
        attempt = next(row for row in snapshot.attempts if row.attempt_id == stage.attempt_id)
        if stage.spec is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Managed stage preparation requires a frozen StageSpec")
        if stage.role == "score" and stage.spec.evaluator_ref in self.open_evaluators:
            return self._prepare_open_score(snapshot, attempt, stage, access)
        source_ref = stage.spec.source_ref or attempt.source_ref
        if source_ref is None:
            return None
        root = self.root / stage.invocation_key
        work = root / "work"
        _project(self._tree(source_ref, access), work, self.store, access)
        cwd = contained_path(work, stage.spec.cwd)
        if not cwd.is_dir() or any(contained_path(cwd, path).exists() for path in stage.spec.outputs.values()):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage cwd or declared output conflicts with the source")
        inputs: dict[str, str] = {}
        for label, binding in stage.spec.inputs.items():
            name = relative_path(label)
            if len(name.parts) != 1 or not isinstance(binding, str):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid stage input binding")
            target = root / "inputs" / label
            if binding.startswith("tree:"):
                tree: OutputTree | None = _capture(
                    contained_path(work, binding.removeprefix("tree:")), self.store, access,
                )
            elif binding.startswith("stage:"):
                tree = self._resolve_stage_binding(snapshot, stage, binding, access)
            elif binding.startswith("artifact:"):
                digest = binding.removeprefix("artifact:")
                ref = d.ArtifactRef(digest)
                if not self.store.verify(ref, access).verified:
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage artifact input could not be verified")
                tree = OutputTree.from_wire({"is_directory": False, "entries": [{"path": ".", "sha256": digest}]})
            else:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Unsupported managed stage input binding")
            if tree is None:
                continue
            _project(tree, target, self.store, access)
            inputs[label] = str(target)
        return cwd, {
            "LOOPLAB_ATTEMPT_ID": stage.attempt_id, "LOOPLAB_CONFIG_DIGEST": attempt.applied_config_digest,
            "LOOPLAB_RUN_DIR": str(root), "LOOPLAB_STAGE_DIR": str(root),
            "LOOPLAB_STAGE_ID": stage.stage_id, "LOOPLAB_OUT_DIR": str(cwd),
            "LOOPLAB_METRICS_PATH": str(cwd / "metrics.json"),
            "LOOPLAB_STAGE_INPUTS": d.canonical_json(inputs).decode(),
            **self._input_env_vars(inputs),
        }

    def _prepare_open_score(
        self, snapshot: d.AuthoritySnapshot, attempt: d.Attempt, stage: d.StageRun, access: d.AccessContext,
    ) -> tuple[Path, dict[str, str]]:
        spec = stage.spec
        if spec is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Open scoring requires a frozen StageSpec")
        experiment = next(row for row in snapshot.experiments if row.experiment_id == attempt.experiment_id)
        revision = next(row for row in snapshot.revisions
                        if (row.study_id, row.protocol_rev) == (attempt.study_id, attempt.protocol_rev))
        if (experiment.eval_contract.inferential_tier != d.InferentialTier.EXPLORATORY
                or revision.scientific_policy != d.ScientificPolicy.EXPLORATORY):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Open scoring requires an exploratory evaluation contract")
        root = self.root / stage.invocation_key
        work = root / "work"
        source_ref = spec.source_ref or attempt.source_ref
        if source_ref is None and attempt.parent_attempt_id:
            parent_for_src = next(
                (row for row in snapshot.attempts if row.attempt_id == attempt.parent_attempt_id), None,
            )
            if parent_for_src is not None:
                source_ref = parent_for_src.source_ref
        if source_ref is not None:
            _project(self._tree(source_ref, access), work, self.store, access)
        else:
            work.mkdir(parents=True, exist_ok=True)
        eval_spec = self.open_evaluator_specs.get(spec.evaluator_ref or "")
        if eval_spec is not None:
            actual_digest = compute_closure_digest(work, eval_spec.argv, eval_spec.closure_files)
            expected_contract = experiment.eval_contract.closure_sha256
            if actual_digest != eval_spec.contract.closure_sha256 or actual_digest != expected_contract:
                raise ProtocolError(
                    ErrorCode.ADMISSION_REFUSED,
                    f"Evaluator {experiment.eval_contract.eval_contract_id!r} closure_sha256 mismatch "
                    "against frozen stage workspace",
                )
        inputs: dict[str, str] = {}
        pred_binding = spec.inputs.get("predictions")
        is_in_attempt = attempt.attempt_kind != "eval" or any(
            isinstance(val, str) and val.startswith("stage:") for val in spec.inputs.values()
        )
        if is_in_attempt:
            for label, binding in spec.inputs.items():
                if not isinstance(binding, str):
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid score stage input binding")
                target = root / "inputs" / label
                if binding.startswith("stage:"):
                    tree = self._resolve_stage_binding(snapshot, stage, binding, access)
                elif binding.startswith("artifact:"):
                    digest = binding.removeprefix("artifact:")
                    ref = d.ArtifactRef(digest)
                    if not self.store.verify(ref, access).verified:
                        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Score artifact input could not be verified")
                    tree = OutputTree.from_wire({"is_directory": False, "entries": [{"path": ".", "sha256": digest}]})
                else:
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Unsupported score stage input binding")
                if tree is None:
                    continue
                _project(tree, target, self.store, access)
                inputs[label] = str(target)
            if stage.spec.inputs and not inputs:
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST,
                    "Open scoring requires verified stage or artifact inputs",
                )
        else:
            digest = str(pred_binding or "").removeprefix("artifact:")
            parent = next((row for row in snapshot.attempts if row.attempt_id == attempt.parent_attempt_id), None)
            if parent is None or not digest or d.ArtifactRef(digest) not in parent.artifact_refs:
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST, "Open scoring requires a settled public prediction manifest",
                )
            producers = tuple(item for item in snapshot.stages if item.attempt_id == parent.attempt_id
                              and item.output_manifest_ref == digest and item.role == "predict")
            manifest = _read_manifest(self.store, access, d.ArtifactRef(digest))
            outputs = manifest.get("outputs", {})
            if len(producers) != 1 or manifest.get("invocation") != producers[0].invocation_key or (
                not isinstance(outputs, Mapping) or "predictions" not in outputs
            ):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Predictions are not bound to the settled parent")
            predictions = root / "inputs" / "predictions"
            _project(OutputTree.from_wire(outputs["predictions"]), predictions, self.store, access)
            inputs["predictions"] = str(predictions)
        return work, {
            "LOOPLAB_ATTEMPT_ID": stage.attempt_id,
            "LOOPLAB_RUN_DIR": str(root),
            "LOOPLAB_STAGE_DIR": str(root),
            "LOOPLAB_OUT_DIR": str(work),
            "LOOPLAB_STAGE_ID": stage.stage_id,
            "LOOPLAB_METRICS_PATH": str(work / "metrics.json"),
            "LOOPLAB_STAGE_INPUTS": d.canonical_json(inputs).decode(),
            **self._input_env_vars(inputs),
        }

    def _extract_output_receipts(
        self, outputs: Mapping[str, OutputTree], access: d.AccessContext,
    ) -> dict[str, object]:
        """Validate any looplab.output-receipt/v1 outputs (< 5 KiB) and return checkpoint metadata."""
        latest_receipt: dict[str, object] = {}
        receipts_by_output: dict[str, dict[str, object]] = {}
        for out_name, tree in sorted(outputs.items()):
            if tree.is_directory or len(tree.entries) != 1 or not tree.entries[0].sha256:
                continue
            blob_ref = d.ArtifactRef(tree.entries[0].sha256)
            try:
                with self.store.open(blob_ref, None, access) as stream:
                    raw = stream.read(MAX_OUTPUT_RECEIPT_BYTES + 1)
                if len(raw) > MAX_OUTPUT_RECEIPT_BYTES:
                    if b'"looplab.output-receipt/v1"' in raw[:512]:
                        raise ProtocolError(
                            ErrorCode.INVALID_REQUEST,
                            f"Output receipt {out_name!r} exceeds {MAX_OUTPUT_RECEIPT_BYTES} byte limit",
                        )
                    continue
                if not raw.lstrip().startswith(b"{"):
                    continue
                parsed = json.loads(raw.decode("utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if isinstance(parsed, Mapping) and parsed.get("schema") == OUTPUT_RECEIPT_SCHEMA_ID:
                validated = validate_output_receipt(parsed)
                entry: dict[str, object] = {
                    "latest": True,
                    "ref": blob_ref.sha256,
                    "external_pin": validated["sha256"],
                    "schema": OUTPUT_RECEIPT_SCHEMA_ID,
                    "output_name": validated["output_name"],
                    "bytes": validated["bytes"],
                    "sha256": validated["sha256"],
                    "local_uri": validated.get("local_uri"),
                    "durable_uri": validated.get("durable_uri"),
                    "step": validated.get("step"),
                    "expected_steps": validated.get("expected_steps"),
                    "verification_scope": validated.get("verification_scope"),
                }
                if isinstance(validated.get("metadata"), Mapping):
                    entry["metadata"] = dict(validated["metadata"])
                receipts_by_output[str(out_name)] = dict(entry)
                latest_receipt = dict(entry)
        if receipts_by_output:
            latest_receipt["receipts_by_output"] = receipts_by_output
        return latest_receipt

    def read_live_progress(self, stage: d.StageRun) -> dict[str, object] | None:
        """Non-blockingly read live PROGRESS.json for a running managed stage to surface step/ETA."""
        if stage.spec is None:
            return None
        root = self.root / stage.invocation_key
        work = root / "work"
        if not work.is_dir():
            return None
        try:
            cwd = contained_path(work, stage.spec.cwd)
        except ProtocolError:
            cwd = work
        for folder in (cwd, work, root):
            candidate = folder / "PROGRESS.json"
            if not candidate.is_file() or candidate.is_symlink():
                continue
            try:
                raw = candidate.read_bytes()
                if len(raw) > 65536:
                    return None
                row = json.loads(raw.decode("utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if not isinstance(row, Mapping):
                continue
            progress: dict[str, object] = {"stage_id": stage.stage_id}
            for key in ("step", "total_steps", "sec_per_step", "steps_per_sec", "eta_s", "loss"):
                val = row.get(key)
                if type(val) is int or (type(val) is float and isfinite(val)):
                    progress[key] = val
            if (
                "eta_s" not in progress
                and isinstance(progress.get("step"), (int, float))
                and isinstance(progress.get("total_steps"), (int, float))
                and progress["total_steps"] >= progress["step"]
            ):
                remaining = float(progress["total_steps"]) - float(progress["step"])
                if isinstance(progress.get("sec_per_step"), (int, float)) and progress["sec_per_step"] > 0:
                    progress["eta_s"] = round(remaining * float(progress["sec_per_step"]), 2)
                elif isinstance(progress.get("steps_per_sec"), (int, float)) and progress["steps_per_sec"] > 0:
                    progress["eta_s"] = round(remaining / float(progress["steps_per_sec"]), 2)
            if len(progress) > 1:
                return progress
        return None

    def settle(
        self, stage: d.StageRun, observed: d.ExecutionObservation, access: d.AccessContext,
    ) -> tuple[d.ExecutionObservation, tuple[d.ArtifactRef, ...]]:
        work = self.root / stage.invocation_key / "work"
        if observed.state != d.StageState.SUCCEEDED:
            return observed, ()
        if stage.spec is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Managed stage settlement requires a frozen StageSpec")
        if not work.is_dir():
            return (replace(observed, state=d.StageState.FAILED) if stage.spec.outputs else observed), ()
        try:
            outputs = _capture_outputs(stage.spec.outputs, contained_path(work, stage.spec.cwd), self.store,
                                       access, max_bytes=self.max_output_bytes)
            for tree in outputs.values():
                _verify_tree(tree, self.store, access)
            # Fail-closed validation on any looplab.output-receipt/v1 output.
            self._extract_output_receipts(outputs, access)
            if self.validate_outputs:
                self.validate_outputs(stage, outputs, self.store, access)
            ref = _put_json(self.store, access, {
                "invocation": stage.invocation_key, "outputs": outputs,
                "stage_id": stage.stage_id, "attempt_id": stage.attempt_id,
            })
        except OSError as error:
            retry = error.errno in {errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EAGAIN, errno.ETIMEDOUT}
            return replace(observed, state=d.StageState.EXITED if retry else d.StageState.FAILED), ()
        except (ValueError, ProtocolError) as error:
            retry = isinstance(error, ProtocolError) and error.detail.retryable
            return replace(observed, state=d.StageState.EXITED if retry else d.StageState.FAILED), ()
        return replace(observed, output_manifest_ref=ref.sha256), (ref,)

    def collect_stage_evidence(
        self, stage: d.StageRun, observed: d.ExecutionObservation,
        artifacts: tuple[d.ArtifactRef, ...], access: d.AccessContext,
    ) -> d.StageEvidence:
        """Read self-reported JSON metrics and output receipts from a managed stage."""
        from looplab.runtime.bash_reconcile import _JSON_LIMIT, _finite_metric, _parse_json, ingest_file

        if observed.state != d.StageState.SUCCEEDED or stage.spec is None:
            return d.StageEvidence()
        external_ckpt: dict[str, object] = {}
        manifest_sha = observed.output_manifest_ref or stage.output_manifest_ref
        if manifest_sha:
            try:
                manifest = _read_manifest(self.store, access, d.ArtifactRef(manifest_sha))
                raw_outs = manifest.get("outputs", {})
                if isinstance(raw_outs, Mapping):
                    parsed_outs = {k: OutputTree.from_wire(v) for k, v in raw_outs.items()}
                    external_ckpt = self._extract_output_receipts(parsed_outs, access)
            except (OSError, ValueError, ProtocolError):
                external_ckpt = {}
        if stage.role == "score":
            evidence = self._collect_open_score_evidence(stage, access)
            return replace(evidence, external_checkpoint=external_ckpt) if external_ckpt else evidence
        root = self.root / stage.invocation_key
        work = root / "work"
        if work.is_dir():
            try:
                cwd = contained_path(work, stage.spec.cwd)
                search_roots = (cwd, root) if cwd != root else (cwd,)
                for folder in search_roots:
                    for candidate in ("metrics.json", "FIT_COMPLETE.json", "PROGRESS.json"):
                        target = contained_path(folder, candidate)
                        if not target.is_file():
                            continue
                        raw_ref = ingest_file(target, self.store, access, max_bytes=_JSON_LIMIT)
                        with self.store.open(raw_ref, None, access) as source:
                            row = _parse_json(source.read(_JSON_LIMIT + 1), candidate)
                        if isinstance(row, Mapping):
                            metrics = {key: value for key, value in row.items() if _finite_metric(value)}
                            if metrics:
                                return d.StageEvidence(
                                    metrics=metrics,
                                    measurement_validity=d.MeasurementValidity.UNVERIFIED_SELF_REPORTED,
                                    evidence_ref=raw_ref.sha256,
                                    artifact_refs=(raw_ref,),
                                    external_checkpoint=external_ckpt,
                                )
            except (OSError, ValueError, RecursionError, ProtocolError):
                pass
        if artifacts or external_ckpt:
            return d.StageEvidence(
                evidence_ref=artifacts[0].sha256 if artifacts else None,
                external_checkpoint=external_ckpt,
            )
        return d.StageEvidence()

    def _collect_open_score_evidence(self, stage: d.StageRun, access: d.AccessContext) -> d.StageEvidence:
        """Read open-evaluator score.json into VALID_OBSERVED metrics when present."""
        from looplab.runtime.bash_reconcile import _JSON_LIMIT, _finite_metric, _parse_json, ingest_file

        work = self.root / stage.invocation_key / "work"
        if not work.is_dir():
            return d.StageEvidence()
        for candidate in ("score.json", "metrics.json"):
            try:
                target = contained_path(work, candidate)
                if not target.is_file():
                    continue
                raw_ref = ingest_file(target, self.store, access, max_bytes=_JSON_LIMIT)
                with self.store.open(raw_ref, None, access) as source:
                    row = _parse_json(source.read(_JSON_LIMIT + 1), candidate)
                if isinstance(row, Mapping):
                    metrics = {key: value for key, value in row.items() if _finite_metric(value)}
                    if metrics:
                        return d.StageEvidence(
                            metrics=metrics,
                            measurement_validity=d.MeasurementValidity.VALID_OBSERVED,
                            evidence_ref=raw_ref.sha256,
                            artifact_refs=(raw_ref,),
                        )
            except (OSError, ValueError, RecursionError, ProtocolError):
                continue
        return d.StageEvidence()
