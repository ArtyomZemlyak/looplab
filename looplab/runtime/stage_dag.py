"""Declarative stage execution, immutable evidence, and cooperative shell markers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
import json
from math import isfinite
import os
from pathlib import Path
import re
import shutil
import stat
from types import MappingProxyType
from typing import Protocol

import yaml

from looplab.adapters.artifacts.local_cas import (
    ArtifactIntegrityError, LocalCASArtifactStore, atomic_file, require_digest,
)
from looplab.core.ports import ArtifactStore
from looplab.core.state_machine import stage_order
from looplab.protocol.commands import decode_value
from looplab.protocol.dto import (
    AccessContext, ArtifactRef, BlobPut, ExecutionProvenance, MaterializationTarget, StageSpec, StageState,
    canonical_json, content_digest,
)
from looplab.protocol.errors import ErrorCode, ProtocolError

from .bash_reconcile import _LOCAL_ACCESS, ingest_file, read_json, run_command
from .workspace import contained_path, relative_path, snapshot_tree, tree_entries

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_MANIFEST_LIMIT = 32 * 1024 * 1024


def _invalid(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.INVALID_REQUEST, message)


def _identifier(name: str) -> str:
    if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name):
        raise _invalid("Expected a stage, attempt, input, or output identifier")
    return name


def _select_path(root: Path, value: str) -> Path:
    path = contained_path(root, value)
    if path == root or any(part.lower() == ".git" for part in path.relative_to(root).parts):
        raise _invalid("An output must name a workspace file or subdirectory")
    return path


def _put_json(store: ArtifactStore, access: AccessContext, data: object) -> ArtifactRef:
    receipt = store.put(BlobPut("application/json"), (canonical_json(data),), access)
    if not receipt.verified:
        raise ArtifactIntegrityError("Stage manifest failed storage verification")
    return receipt.ref


def _read_manifest(store: ArtifactStore, access: AccessContext, ref: ArtifactRef) -> dict:
    try:
        with store.open(ref, None, access) as stream:
            payload = stream.read(_MANIFEST_LIMIT + 1)
        if len(payload) > _MANIFEST_LIMIT:
            raise ValueError("Manifest exceeds the size limit")
        row = json.loads(payload)
        if not isinstance(row, dict):
            raise ValueError("Manifest must be an object")
        return row
    except (FileNotFoundError, ValueError, RecursionError) as exc:
        raise ArtifactIntegrityError("Missing or invalid stage manifest") from exc


@dataclass(frozen=True, slots=True)
class TreeEntry:
    path: str
    sha256: str | None = None
    executable: bool = False


@dataclass(frozen=True, slots=True)
class OutputTree:
    is_directory: bool
    entries: tuple[TreeEntry, ...]

    @classmethod
    def from_wire(cls, row: dict) -> OutputTree:
        try:
            if type(row["is_directory"]) is not bool:
                raise ValueError("Invalid tree kind")
            entries = tuple(TreeEntry(**entry) for entry in row["entries"])
            tree = cls(row["is_directory"], entries)
            if tree.is_directory:
                names: set[str] = set()
                for entry in entries:
                    path = relative_path(entry.path)
                    if not path.parts or path.as_posix() != entry.path or entry.path in names:
                        raise ValueError("Invalid or duplicate directory member")
                    names.add(entry.path)
            elif len(entries) != 1 or entries[0].path != "." or entries[0].sha256 is None:
                raise ValueError("Invalid file projection")
            for entry in entries:
                if entry.sha256 is not None:
                    require_digest(entry.sha256)
                if type(entry.executable) is not bool:
                    raise ValueError("Invalid executable flag")
            return tree
        except (KeyError, ValueError, TypeError, ProtocolError) as exc:
            raise ArtifactIntegrityError("Invalid output-tree manifest") from exc


def _capture(path: Path, store: ArtifactStore, access: AccessContext, max_bytes: int | None = None) -> OutputTree:
    def file_entry(source: Path, name: str) -> TreeEntry:
        ref = ingest_file(source, store, access, max_bytes=max_bytes)
        return TreeEntry(name, ref.sha256, bool(source.lstat().st_mode & stat.S_IXUSR))

    if stat.S_ISDIR(path.lstat().st_mode):
        entries = tuple(
            TreeEntry(member.relative_to(path).as_posix()) if is_dir
            else file_entry(member, member.relative_to(path).as_posix())
            for member, is_dir in tree_entries(path)
        )
        return OutputTree(True, entries)
    return OutputTree(False, (file_entry(path, "."),))


def _verify_tree(tree: OutputTree, store: ArtifactStore, access: AccessContext) -> None:
    for entry in tree.entries:
        if entry.sha256 is not None:
            ref = ArtifactRef(entry.sha256)
            receipt = store.verify(ref, access)
            if not receipt.verified or receipt.ref != ref:
                raise ArtifactIntegrityError("Stage output is missing or failed digest verification")


def _project(
    tree: OutputTree, path: Path, store: ArtifactStore, access: AccessContext, *, ephemeral: bool = False,
) -> None:
    if tree.is_directory:
        path.mkdir(parents=True, exist_ok=False)
    for entry in tree.entries:
        destination = contained_path(path, entry.path)
        if entry.sha256 is None:
            destination.mkdir()
        else:
            target = MaterializationTarget(str(destination), ephemeral=ephemeral)
            receipt = store.materialize(ArtifactRef(entry.sha256), target, access)
            if not receipt.verified or receipt.ref.sha256 != entry.sha256:
                raise ArtifactIntegrityError("Stage output could not be projected")
            destination.chmod(0o555 if entry.executable else 0o444)


def _capture_outputs(
    outputs: Mapping[str, object], cwd: Path, store: ArtifactStore, access: AccessContext,
    *, max_bytes: int | None = None,
) -> dict[str, OutputTree]:
    return {_identifier(name): _capture(_select_path(cwd, path), store, access, max_bytes)
            for name, path in sorted(outputs.items())}


@dataclass(frozen=True, slots=True)
class StageResult:
    stage_id: str
    state: StageState
    cache_key: str | None = None
    output_manifest_ref: ArtifactRef | None = None
    reused_from_attempt: str | None = None
    exit_code: int | None = None
    stdout_path: Path | None = None
    stderr_path: Path | None = None
    detail: str | None = None

    def wire(self) -> dict[str, object]:
        return {
            "stage_id": self.stage_id, "state": self.state, "cache_key": self.cache_key,
            "provenance_level": ExecutionProvenance.STAGED_VERIFIED,
            "output_manifest_ref": self.output_manifest_ref, "reused_from_attempt": self.reused_from_attempt,
            "exit_code": self.exit_code, "stdout_path": str(self.stdout_path) if self.stdout_path else None,
            "stderr_path": str(self.stderr_path) if self.stderr_path else None, "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class _Producer:
    attempt_id: str
    ref: ArtifactRef
    outputs: Mapping[str, OutputTree]
    key: str


class StageExecutor(Protocol):
    def __call__(
        self, argv: Sequence[str], cwd: Path, env: Mapping[str, str], stdout: Path, stderr: Path,
        *, timeout_s: float | None = None,
    ) -> tuple[int, bool]: ...


@dataclass(frozen=True, slots=True)
class _Attempt:
    root: Path
    attempt_id: str
    snapshot_digest: str
    commands: Mapping[str, tuple[str, ...]]
    env: Mapping[str, str]
    input_artifacts: Mapping[str, ArtifactRef]
    code_digest: str | Mapping[str, str] | None
    runtime_digest: str
    measurement_digest: str
    execute: StageExecutor
    producers: dict[str, _Producer] = field(default_factory=dict)

    @property
    def source(self) -> Path:
        return self.root / "source"


@dataclass(frozen=True, slots=True)
class _StagePlan:
    key: str
    inputs: Mapping[str, OutputTree]


@dataclass(frozen=True, slots=True)
class _Checkpoint:
    ref: ArtifactRef
    tree: OutputTree
    store: ArtifactStore


class StageDAG:
    """Execute local, staged commands in fresh workspaces.

    Automatic reuse requires a hermetic stage, a pinned runtime, and an executor
    supplied by a caller that can attest containment. Explicit resumes verify the
    recorded producer and bytes.
    A bound scorer is resolved by the caller that owns the evaluator registry.
    """

    def __init__(
        self, stages: Sequence[StageSpec], *, cache_dir: str | os.PathLike[str],
        store: ArtifactStore | None = None, access: AccessContext = _LOCAL_ACCESS,
    ) -> None:
        self.order = stage_order(tuple(stages))
        self.stages = tuple(stages)
        self._by_id = {_identifier(stage.stage_id): stage for stage in self.stages}
        self.cache_dir = Path(cache_dir).resolve()
        self.index = self.cache_dir / content_digest(access.namespace_id)
        self.store = store if store is not None else LocalCASArtifactStore(self.cache_dir / "storage")
        self.access = access
        for stage in stages:
            relative_path(stage.cwd)
            if not stage.valid_environment():
                raise _invalid("Invalid or reserved stage environment")
            if stage.cache not in {"hermetic", "declared", "disabled"} or (
                stage.timeout_s is not None and (not isfinite(stage.timeout_s) or stage.timeout_s <= 0)
            ):
                raise _invalid("Invalid stage cache policy or deadline")
            if stage.evaluator_ref and stage.argv:
                raise _invalid("An evaluator stage must use its bound evaluator instead of an argument vector")
            for target in stage.outputs.values():
                if not relative_path(target).parts:
                    raise _invalid("Stage outputs must name a file or subdirectory")
            for name in (*stage.inputs, *stage.outputs):
                _identifier(name)
            for source in stage.inputs.values():
                if isinstance(source, str) and source.startswith("stage:"):
                    parent, separator, label = source[6:].partition("/")
                    if not separator or parent not in stage.needs or label not in self._by_id[parent].outputs:
                        raise _invalid("Stage inputs require a declared producer dependency and output")

    @classmethod
    def from_yaml(
        cls, manifest: str | os.PathLike[str], *, cache_dir: str | os.PathLike[str] = ".looplab/stage-cache",
        store: ArtifactStore | None = None, access: AccessContext = _LOCAL_ACCESS,
    ) -> StageDAG:
        with Path(manifest).open(encoding="utf-8") as source:
            try:
                row = yaml.safe_load(source)
            except (yaml.YAMLError, RecursionError) as exc:
                raise _invalid("Malformed stage YAML") from exc
        if (
            not isinstance(row, dict)
            or row.get("api_version") != "looplab.stages/v1"
            or not isinstance(row.get("stages"), list)
        ):
            raise _invalid("Expected a looplab.stages/v1 manifest with a stage list")
        stages = []
        for raw in row["stages"]:
            if not isinstance(raw, dict):
                raise _invalid("Each stage must be a mapping")
            options = dict(raw)
            command = options.pop("run", {})
            if "id" in options:
                if "stage_id" in options:
                    raise _invalid("Stage must provide one stage ID")
                options["stage_id"] = options.pop("id")
            if (not isinstance(command, dict) or command.keys() - {"argv", "cwd", "env"}
                or command.keys() & options.keys()):
                raise _invalid("Stage run must contain an argument vector and optional cwd")
            resources = options.get("resources")
            if isinstance(resources, dict) and "accelerators" in resources:
                resources = dict(resources)
                accelerators = resources.pop("accelerators")
                aliases = {"vendor": "accelerator_vendor", "count": "accelerator_count",
                           "model": "accelerator_model", "memory_mib": "accelerator_memory_mib",
                           "topology": "topology", "gang": "gang", "indices": "gpu_indices"}
                if not isinstance(accelerators, dict) or accelerators.keys() - aliases.keys():
                    raise _invalid("Invalid accelerator resource declaration")
                for name, value in accelerators.items():
                    field = aliases[name]
                    if field in resources:
                        raise _invalid("Accelerator resources cannot be declared twice")
                    resources[field] = value
                options["resources"] = resources
            stages.append(decode_value(StageSpec, {**options, **command}))
        return cls(stages, cache_dir=cache_dir, store=store, access=access)

    @classmethod
    def linear(
        cls, commands: Mapping[str, Sequence[str]], *, cache_dir: str | os.PathLike[str],
        store: ArtifactStore | None = None, access: AccessContext = _LOCAL_ACCESS,
    ) -> StageDAG:
        """Construct the default prep, train, eval, post sequence from supplied commands."""
        roles = {"prep": "prepare", "train": "fit", "eval": "score", "post": "postprocess"}
        if commands.keys() - roles.keys():
            raise _invalid("Custom stages require explicit StageSpec records")
        stages: list[StageSpec] = []
        for name, role in roles.items():
            if name in commands:
                stages.append(StageSpec(name, role, tuple(commands[name]),
                                        needs=(stages[-1].stage_id,) if stages else ()))
        return cls(stages, cache_dir=cache_dir, store=store, access=access)

    def _plan(self, resume_from: str | None) -> tuple[set[str], set[str]]:
        if resume_from is None:
            return set(self.order), set()
        if resume_from not in self._by_id:
            raise _invalid("Resume stage is not present in the DAG")
        run = {resume_from}
        for name in self.order:
            if run.intersection(self._by_id[name].needs):
                run.add(name)
        required = set(run)
        for name in reversed(self.order):
            if name in required:
                required.update(self._by_id[name].needs)
        return run, required - run

    def _inputs(
        self, stage: StageSpec, source: Path, producers: Mapping[str, _Producer],
        inputs: Mapping[str, ArtifactRef],
    ) -> dict[str, OutputTree]:
        trees = {}
        for label, item in sorted(stage.inputs.items()):
            if isinstance(item, str) and item.startswith("tree:"):
                trees[label] = _capture(contained_path(source, item[5:]), self.store, self.access)
            elif isinstance(item, str) and item.startswith("stage:"):
                parent, name = item[6:].split("/", 1)
                trees[label] = producers[parent].outputs[name]
            else:
                ref = item if isinstance(item, ArtifactRef) else inputs.get(item) if isinstance(item, str) else None
                if ref is None and isinstance(item, str) and item.startswith("sha256:"):
                    ref = ArtifactRef(require_digest(item[7:]))
                if ref is None:
                    raise _invalid(f"External stage input {label!r} has no verified artifact binding")
                trees[label] = OutputTree(False, (TreeEntry(".", ref.sha256),))
                _verify_tree(trees[label], self.store, self.access)
        return trees

    def _producer(self, path: Path, stage_id: str, key: str, *, explicit: bool) -> _Producer:
        pointer = read_json(path)
        if not isinstance(pointer, dict) or not isinstance(pointer.get("manifest"), str):
            raise ArtifactIntegrityError("Invalid stage cache pointer")
        ref = ArtifactRef(require_digest(pointer["manifest"]))
        row = _read_manifest(self.store, self.access, ref)
        producer_key = require_digest(row.get("cache_key"))
        if row.get("stage_id") != stage_id or (
            producer_key != key and (not explicit or row.get("base_cache_key") != key)
        ):
            raise ArtifactIntegrityError("Stage producer does not match the current stage identity")
        try:
            attempt = _identifier(row["attempt_id"])
            outputs = {name: OutputTree.from_wire(value) for name, value in row["outputs"].items()}
        except (KeyError, AttributeError, ProtocolError) as exc:
            raise ArtifactIntegrityError("Invalid stage producer manifest") from exc
        if outputs.keys() != self._by_id[stage_id].outputs.keys():
            raise ArtifactIntegrityError("Stage output names differ from the producer manifest")
        for tree in outputs.values():
            _verify_tree(tree, self.store, self.access)
        return _Producer(attempt, ref, MappingProxyType(outputs), producer_key)

    def _record(
        self, stage: StageSpec, key: str, base_key: str, attempt: str, outputs: Mapping[str, OutputTree],
    ) -> _Producer:
        ref = _put_json(self.store, self.access, {
            "stage_id": stage.stage_id, "cache_key": key, "base_cache_key": base_key,
            "attempt_id": attempt, "outputs": outputs,
        })
        data = (canonical_json({"manifest": ref.sha256}),)
        atomic_file(self.index / "attempts" / attempt / f"{stage.stage_id}.json", data)
        if stage.cache != "disabled":
            # The first verified producer remains the default explicit reuse source.
            with suppress(FileExistsError):
                atomic_file(self.index / "keys" / f"{key}.json", data)
        return _Producer(attempt, ref, outputs, key)

    def _bind_commands(
        self, names: set[str], evaluator: Callable[[str], Sequence[str]] | None,
    ) -> dict[str, tuple[str, ...]]:
        """Validate all commands needed to execute or prove reuse."""
        commands: dict[str, tuple[str, ...]] = {}
        for name in self.order:
            if name not in names:
                continue
            stage = self._by_id[name]
            command = evaluator(stage.evaluator_ref) if stage.evaluator_ref and evaluator else stage.argv
            if (
                isinstance(command, str) or not command
                or any(not isinstance(arg, str) or "\0" in arg for arg in command)
            ):
                raise _invalid(f"Stage {name} has no valid bound command")
            commands[name] = tuple(command)
        return commands

    def _stage_plan(self, stage: StageSpec, attempt: _Attempt) -> _StagePlan:
        """Bind a cache key to the inputs and verified prerequisite outputs."""
        trees = self._inputs(stage, attempt.source, attempt.producers, attempt.input_artifacts)
        code = attempt.code_digest
        if isinstance(code, Mapping):
            stage_src = stage.source_ref.sha256 if stage.source_ref is not None else attempt.snapshot_digest
            code = code.get(stage.stage_id, stage_src)
        elif code is None and stage.source_ref is not None:
            code = stage.source_ref.sha256
        dependencies = {
            parent: (attempt.producers[parent].key, attempt.producers[parent].outputs)
            for parent in stage.needs
        }
        key = content_digest((
            stage, attempt.commands[stage.stage_id], trees, dependencies, attempt.env,
            code or attempt.snapshot_digest, attempt.runtime_digest, attempt.measurement_digest,
        ))
        return _StagePlan(key, trees)

    def _record_reuse(self, name: str, attempt: _Attempt, producer: _Producer) -> StageResult:
        """Attach an existing verified producer to the current attempt."""
        atomic_file(
            self.index / "attempts" / attempt.attempt_id / f"{name}.json",
            (canonical_json({"manifest": producer.ref.sha256}),),
        )
        attempt.producers[name] = producer
        return StageResult(name, StageState.REUSED, producer.key, producer.ref, producer.attempt_id)

    def _verify_prerequisites(
        self, attempt: _Attempt, reuse: set[str], previous: str | None, resume_from: str | None,
    ) -> dict[str, _Producer]:
        """Verify the entire skipped frontier before dispatching any command."""
        results: dict[str, _Producer] = {}
        for name in self.order:
            if name not in reuse:
                continue
            key = self._stage_plan(self._by_id[name], attempt).key
            path = (self.index / "attempts" / previous / f"{name}.json" if previous
                    else self.index / "keys" / f"{key}.json")
            try:
                producer = self._producer(path, name, key, explicit=previous is not None)
                if previous is not None and producer.attempt_id != previous:
                    # A previous resume may point directly to the original immutable producer.
                    original = self.index / "attempts" / producer.attempt_id / f"{name}.json"
                    if read_json(original) != {"manifest": producer.ref.sha256}:
                        raise ArtifactIntegrityError("Stage reuse is missing its original producer receipt")
                attempt.producers[name] = producer
                results[name] = producer
            except (OSError, ValueError, ProtocolError) as exc:
                message = f"Cannot resume {resume_from}: no verified producer for {name}"
                raise ArtifactIntegrityError(message) from exc
        return results

    def _stage_environment(
        self, stage_dir: Path, cwd: Path, stage: StageSpec, attempt: _Attempt, plan: _StagePlan,
    ) -> dict[str, str]:
        """Project the verified inputs and expose the stage's scoped paths."""
        input_paths: dict[str, str] = {}
        for label, tree in plan.inputs.items():
            target = stage_dir / "inputs" / label
            _project(tree, target, self.store, self.access)
            input_paths[label] = str(target)
        return {
            **attempt.env, **stage.env,
            "LOOPLAB_RUN_DIR": str(attempt.root),
            "LOOPLAB_STAGE_DIR": str(stage_dir),
            "LOOPLAB_STAGE_ID": stage.stage_id,
            "LOOPLAB_STAGE_CACHE_KEY": plan.key,
            "LOOPLAB_METRICS_PATH": str(stage_dir / "metrics.json"),
            "LOOPLAB_OUT_DIR": str(cwd),
            "LOOPLAB_STAGE_INPUTS": canonical_json(input_paths).decode(),
        }

    def _execute_stage(
        self, stage: StageSpec, attempt: _Attempt, plan: _StagePlan, checkpoint: _Checkpoint | None,
    ) -> StageResult:
        """Prepare a fresh stage and record its command outcome and outputs."""
        name = stage.stage_id
        stage_dir = attempt.root / "stages" / name
        stage_dir.mkdir(parents=True)
        work = stage_dir / "work"
        shutil.copytree(attempt.source, work)
        cwd = contained_path(work, stage.cwd)
        stage_env = self._stage_environment(stage_dir, cwd, stage, attempt, plan)
        key = plan.key
        if checkpoint is not None:
            target = stage_dir / "resume-checkpoint"
            _project(checkpoint.tree, target, checkpoint.store, _LOCAL_ACCESS)
            stage_env["LOOPLAB_RESUME_FROM_CHECKPOINT"] = str(target)
            key = content_digest((key, checkpoint.ref.sha256))

        stdout, stderr = stage_dir / "stdout.log", stage_dir / "stderr.log"
        exit_code, detail = None, None
        producer = None
        try:
            if any(_select_path(cwd, path).exists() for path in stage.outputs.values()):
                raise _invalid("Declared output already exists in the fresh stage workspace")
            exit_code, timed_out = attempt.execute(
                attempt.commands[name], cwd, stage_env, stdout, stderr, timeout_s=stage.timeout_s,
            )
            if timed_out or exit_code:
                detail = "Stage exceeded its deadline" if timed_out else f"Command exited with {exit_code}"
            else:
                outputs = _capture_outputs(stage.outputs, cwd, self.store, self.access)
                producer = self._record(stage, key, plan.key, attempt.attempt_id, outputs)
                attempt.producers[name] = producer
        except (OSError, ValueError, RecursionError, ProtocolError) as exc:
            detail = str(exc)
        return StageResult(
            name, StageState.SUCCEEDED if producer else StageState.FAILED, key,
            producer.ref if producer else None, exit_code=exit_code,
            stdout_path=stdout, stderr_path=stderr, detail=detail,
        )

    def _run_stage(
        self, stage: StageSpec, attempt: _Attempt, *, allow_cache: bool,
        plan: _StagePlan | None = None, checkpoint: _Checkpoint | None = None,
    ) -> StageResult:
        """Select verified reuse or dispatch once all prerequisites succeed."""
        name = stage.stage_id
        if any(parent not in attempt.producers for parent in stage.needs):
            return StageResult(name, StageState.SKIPPED, detail="A prerequisite did not succeed")
        if plan is None:
            plan = self._stage_plan(stage, attempt)
        if allow_cache and stage.cache == "hermetic":
            path = self.index / "keys" / f"{plan.key}.json"
            try:
                producer = self._producer(path, name, plan.key, explicit=False)
            except FileNotFoundError:
                # A missing producer pointer is a cache miss. Receipt write failures still propagate.
                pass
            else:
                return self._record_reuse(name, attempt, producer)
        return self._execute_stage(stage, attempt, plan, checkpoint)

    def run(
        self, workspace: str | os.PathLike[str], run_dir: str | os.PathLike[str], *,
        attempt_id: str | None = None, resume_of: str | None = None, resume_from: str | None = None,
        resume_from_checkpoint: str | os.PathLike[str] | None = None,
        input_artifacts: Mapping[str, ArtifactRef] | None = None, env: Mapping[str, str] | None = None,
        code_digest: str | Mapping[str, str] | None = None, runtime_digest: str = "",
        measurement_digest: str = "", hermetic: bool = False,
        evaluator: Callable[[str], Sequence[str]] | None = None, executor: StageExecutor | None = None,
    ) -> dict[str, StageResult]:
        """Execute the DAG or resume its descendants from verified evidence."""
        if (resume_of is not None or resume_from_checkpoint is not None) and resume_from is None:
            raise _invalid("A resume source requires a target stage")
        if hermetic and (not runtime_digest or executor is None or executor is run_command):
            raise _invalid("Hermetic caching requires a pinned runtime identity and a contained executor")
        run, reuse = self._plan(resume_from)
        source = Path(workspace).resolve(strict=True)
        requested_root = Path(run_dir).absolute()
        root = requested_root.resolve()
        if root == source or any(part.lower() == ".git" for part in root.parts):
            raise _invalid("Run state must be separate from source and Git metadata")
        attempt_name = _identifier(attempt_id or requested_root.name)
        previous = _identifier(resume_of) if resume_of is not None else None
        command_env = {"PATH": os.defpath, **(env or {})}
        if any(name.startswith("LOOPLAB_") for name in command_env):
            raise _invalid("LoopLab stage environment variables are reserved")
        commands = self._bind_commands(run | reuse, evaluator)

        requested_root.mkdir(parents=True, exist_ok=False)
        try:
            root = requested_root.resolve()
            snapshot_digest = snapshot_tree(source, root / "source", excluded=frozenset({root, self.cache_dir}))
            attempt = _Attempt(
                root, attempt_name, snapshot_digest, commands, command_env, input_artifacts or {},
                code_digest, runtime_digest, measurement_digest, executor if executor is not None else run_command,
            )

            reused = self._verify_prerequisites(attempt, reuse, previous, resume_from)
            checkpoint_plan, checkpoint = None, None
            if resume_from_checkpoint is not None and resume_from is not None:
                checkpoint_plan = self._stage_plan(self._by_id[resume_from], attempt)
                checkpoint = _load_checkpoint(Path(resume_from_checkpoint), resume_from, checkpoint_plan.key)

            self.index.joinpath("attempts", attempt_name).mkdir(parents=True, exist_ok=False)
        except (OSError, ValueError, ProtocolError):
            shutil.rmtree(requested_root, ignore_errors=True)
            raise
        results: dict[str, StageResult] = {}
        for name in self.order:
            if name in run:
                results[name] = self._run_stage(
                    self._by_id[name], attempt, allow_cache=resume_from is None and hermetic,
                    plan=checkpoint_plan if name == resume_from else None,
                    checkpoint=checkpoint if name == resume_from else None,
                )
            elif name in reused:
                results[name] = self._record_reuse(name, attempt, reused[name])
            else:
                results[name] = StageResult(name, StageState.SKIPPED)
        atomic_file(root / "stages.json", (canonical_json({name: row.wire() for name, row in results.items()}),))
        return results


def _marker_root(stage_id: str) -> Path:
    expected = os.environ.get("LOOPLAB_STAGE_ID")
    if expected is not None and expected != stage_id:
        raise _invalid("Stage marker does not bind to the active stage")
    stage_dir = os.environ.get("LOOPLAB_STAGE_DIR")
    if not stage_dir:
        raise _invalid("Stage markers require a LoopLab command environment")
    return Path(stage_dir) / "markers" / _identifier(stage_id)


def stage_begin(stage_id: str) -> dict[str, object]:
    """Record the start and return the input paths and output directory for the shell."""
    root = _marker_root(stage_id)
    row = {"stage_id": stage_id, "cwd": str(Path.cwd()), "cache_key": os.environ.get("LOOPLAB_STAGE_CACHE_KEY"),
           "inputs": json.loads(os.environ.get("LOOPLAB_STAGE_INPUTS", "{}")),
           "output_dir": os.environ.get("LOOPLAB_OUT_DIR", str(Path.cwd()))}
    atomic_file(root / "begin.json", (canonical_json(row),))
    return row


def _active_marker(stage_id: str) -> tuple[Path, dict]:
    root = _marker_root(stage_id)
    row = read_json(root / "begin.json")
    if not isinstance(row, dict) or row.get("stage_id") != stage_id or row.get("cwd") != str(Path.cwd()):
        raise _invalid("Stage marker requires a matching stage begin in this workspace")
    if (root / "done.json").exists():
        raise _invalid("The stage is already sealed")
    return root, row


def _checkpoint_stage(stage_id: str | None) -> str:
    name = stage_id or os.environ.get("LOOPLAB_STAGE_ID")
    if name:
        return _identifier(name)
    stage_dir = os.environ.get("LOOPLAB_STAGE_DIR")
    if not stage_dir:
        raise _invalid("Stage markers require a LoopLab command environment")
    active = [entry.parent.name for entry in (Path(stage_dir) / "markers").glob("*/begin.json")
              if not entry.with_name("done.json").exists()]
    if len(active) != 1:
        raise _invalid("Checkpoint requires the ID of an active stage")
    return _identifier(active[0])


def _marker_path(path: str | os.PathLike[str]) -> Path:
    raw = Path(path)
    cwd = Path.cwd()
    if not raw.is_absolute():
        return _select_path(cwd, raw.as_posix())
    output = Path(os.environ.get("LOOPLAB_OUT_DIR", str(cwd)))
    for candidate in (output, cwd):
        if raw.is_relative_to(candidate):
            return _select_path(candidate, raw.relative_to(candidate).as_posix())
    raise _invalid("Stage marker path must be inside the current workspace or output directory")


def stage_checkpoint(
    path: str | os.PathLike[str], *, step: int, metadata: Mapping[str, object] | None = None,
    stage_id: str | None = None,
) -> ArtifactRef:
    """Seal stable checkpoint bytes, then publish an immutable step receipt."""
    name = _checkpoint_stage(stage_id)
    if type(step) is not int or step < 0 or metadata is not None and not isinstance(metadata, Mapping):
        raise _invalid("Checkpoint requires a nonnegative step and object metadata")
    root, row = _active_marker(name)
    store = LocalCASArtifactStore(root / "storage")
    tree = _capture(_marker_path(path), store, _LOCAL_ACCESS)
    marker = {"stage_id": name, "cache_key": row["cache_key"], "step": step,
              "metadata": metadata or {}, "checkpoint": tree}
    ref = _put_json(store, _LOCAL_ACCESS, marker)
    atomic_file(root / "checkpoints" / f"{step}.json", (canonical_json({"manifest": ref.sha256}),))
    return ref


def _load_checkpoint(path: Path, stage_id: str, key: str) -> _Checkpoint:
    pointer = read_json(path)
    if not isinstance(pointer, dict) or not isinstance(pointer.get("manifest"), str):
        raise _invalid("Resume checkpoint must be a stage checkpoint receipt")
    store = LocalCASArtifactStore(path.parent.parent / "storage")
    ref = ArtifactRef(require_digest(pointer["manifest"]))
    row = _read_manifest(store, _LOCAL_ACCESS, ref)
    if row.get("stage_id") != stage_id or row.get("cache_key") != key:
        raise ArtifactIntegrityError("Checkpoint does not match this stage identity")
    tree = OutputTree.from_wire(row.get("checkpoint", {}))
    _verify_tree(tree, store, _LOCAL_ACCESS)
    return _Checkpoint(ref, tree, store)


def stage_done(stage_id: str, *, outputs: Mapping[str, object] | str | os.PathLike[str]) -> dict[str, str]:
    """Seal outputs explicitly named by the shell in a verified manifest."""
    root, row = _active_marker(stage_id)
    mapping = outputs if isinstance(outputs, Mapping) else read_json(_marker_path(outputs))
    if not isinstance(mapping, Mapping):
        raise _invalid("Stage outputs must be an object mapping names to paths")
    store = LocalCASArtifactStore(root / "storage")
    captured = {_identifier(name): _capture(_marker_path(path), store, _LOCAL_ACCESS)
                for name, path in sorted(mapping.items())}
    ref = _put_json(store, _LOCAL_ACCESS, {"stage_id": stage_id, "cache_key": row["cache_key"], "outputs": captured})
    result = {"manifest": ref.sha256}
    atomic_file(root / "done.json", (canonical_json(result),))
    return result
