"""Private, content-addressed workspaces for the native stage consumer."""

from __future__ import annotations

from dataclasses import replace
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from looplab_v2.core.ports import ArtifactStore
from looplab_v2.protocol import dto as d
from looplab_v2.protocol.errors import ErrorCode, ProtocolError
from looplab_v2.runtime.stage_dag import (
    OutputTree, _capture, _capture_outputs, _project, _put_json, _read_manifest, _verify_tree,
)
from looplab_v2.runtime.workspace import contained_path, relative_path, snapshot_tree


def capture_source(
    source: Path, store: ArtifactStore, access: d.AccessContext, *, excluded: set[Path],
) -> d.ArtifactRef:
    """Freeze bytes first, then store a verifiable manifest of the frozen files."""
    with TemporaryDirectory(prefix="looplab-source-") as directory:
        tree = Path(directory) / "source"
        snapshot_tree(source, tree, excluded=frozenset(excluded))
        return _put_json(store, access, {"source": _capture(tree, store, access)})


class ManagedStageFiles:
    def __init__(
        self, root: Path, store: ArtifactStore, *,
        protected_execution: Callable[[d.Attempt, tuple[d.StageSpec, ...], d.AccessContext], None] | None = None,
    ) -> None:
        self.root = root
        self.store = store
        self._protected_execution = protected_execution

    def _tree(self, ref: d.ArtifactRef, access: d.AccessContext) -> OutputTree:
        row = _read_manifest(self.store, access, ref)
        if "source" not in row:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Missing source tree in the snapshot")
        tree = OutputTree.from_wire(row["source"])
        if not tree.is_directory or any(".git" in relative_path(entry.path).parts for entry in tree.entries):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid source-tree boundary")
        return tree

    def validate(self, attempt: d.Attempt, stages: tuple[d.StageSpec, ...], access: d.AccessContext) -> None:
        # The default local process backend has no separate scorer principal.
        if any(stage.role == "score" for stage in stages):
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

    def prepare(
        self, snapshot: d.AuthoritySnapshot, stage: d.StageRun, access: d.AccessContext,
    ) -> tuple[Path, dict[str, str]] | None:
        attempt = next(row for row in snapshot.attempts if row.attempt_id == stage.attempt_id)
        if attempt.source_ref is None:
            return None
        assert stage.spec is not None
        root = self.root / stage.invocation_key
        work = root / "work"
        _project(self._tree(attempt.source_ref, access), work, self.store, access)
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
                tree = _capture(contained_path(work, binding.removeprefix("tree:")), self.store, access)
            elif binding.startswith("stage:"):
                producer_id, _, output = binding.removeprefix("stage:").partition("/")
                producer = next((row for row in snapshot.stages if row.attempt_id == stage.attempt_id
                                 and row.stage_id == producer_id and row.output_manifest_ref), None)
                if producer is None or producer_id not in stage.spec.needs:
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage input requires a verified dependency")
                manifest = _read_manifest(self.store, access, d.ArtifactRef(producer.output_manifest_ref))
                if (manifest.get("invocation") != producer.invocation_key or output not in manifest["outputs"]):
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage output is missing from its producer")
                tree = OutputTree.from_wire(manifest["outputs"][output])
            else:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Unsupported managed stage input binding")
            _project(tree, target, self.store, access)
            inputs[label] = str(target)
        return cwd, {
            "LOOPLAB_RUN_DIR": str(root), "LOOPLAB_STAGE_DIR": str(root),
            "LOOPLAB_STAGE_ID": stage.stage_id, "LOOPLAB_OUT_DIR": str(cwd),
            "LOOPLAB_STAGE_INPUTS": d.canonical_json(inputs).decode(),
        }

    def settle(
        self, stage: d.StageRun, observed: d.ExecutionObservation, access: d.AccessContext,
    ) -> tuple[d.ExecutionObservation, tuple[d.ArtifactRef, ...]]:
        work = self.root / stage.invocation_key / "work"
        if observed.state != d.StageState.SUCCEEDED or not work.is_dir():
            return observed, ()
        assert stage.spec is not None
        try:
            outputs = _capture_outputs(stage.spec.outputs, contained_path(work, stage.spec.cwd), self.store, access)
            ref = _put_json(self.store, access, {"invocation": stage.invocation_key, "outputs": outputs})
        except (OSError, ValueError, ProtocolError):
            return replace(observed, state=d.StageState.FAILED), ()
        return replace(observed, output_manifest_ref=ref.sha256), (ref,)
