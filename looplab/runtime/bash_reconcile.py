"""Observe ordinary commands and import out-of-band evidence without authority writes."""

from __future__ import annotations

import argparse
from contextlib import suppress
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
from math import isfinite
import os
from pathlib import Path
import signal
import subprocess
import sys
from types import MappingProxyType
from typing import Iterator
from uuid import uuid4

from looplab.adapters.artifacts.local_cas import (
    ArtifactIntegrityError, LocalCASArtifactStore, atomic_file, file_chunks, open_regular, require_digest,
)
from looplab.core.ports import ArtifactStore
from looplab.protocol.dto import (
    AccessContext, ArtifactRef, BlobPut, ExecutionProvenance, MeasurementValidity, canonical_json,
)
from looplab.protocol.errors import ProtocolError

from .workspace import contained_path, tree_entries

_JSON_LIMIT = 1024 * 1024
_LOCAL_ACCESS = AccessContext("local-runtime", "local", role="owner")


def _parse_json(encoded: bytes, name: str) -> object:
    if len(encoded) > _JSON_LIMIT:
        raise ValueError(f"{name} exceeds the JSON size limit")

    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{name} contains duplicate keys")
            result[key] = value
        return result

    return json.loads(encoded, object_pairs_hook=unique)


def read_output_receipt(ref: ArtifactRef, store: ArtifactStore, access: AccessContext) -> Mapping:
    """Parse only bounded JSON from the sealed bytes that downstream stages will see."""
    from hashlib import sha256

    with store.open(ref, None, access) as stream:
        raw = stream.read(_JSON_LIMIT + 1)
    if sha256(raw).hexdigest() != ref.sha256:
        raise ValueError("Receipt exceeds limit or differs from stored bytes")
    row = _parse_json(raw, "stage receipt")
    if not isinstance(row, dict) or not row:
        raise ValueError("Expected a nonempty receipt object")
    return row


def read_json(path: Path) -> object:
    with open_regular(path) as source:
        return _parse_json(source.read(_JSON_LIMIT + 1), path.name)


def ingest_file(
    path: Path, store: ArtifactStore, access: AccessContext, *, max_bytes: int | None = None,
) -> ArtifactRef:
    """Capture a stable read from an untrusted drop location."""
    with open_regular(path) as source:
        before = os.fstat(source.fileno())
        if max_bytes is not None and before.st_size > max_bytes:
            raise ValueError(f"{path.name} exceeds the evidence size limit")

        def stable_chunks() -> Iterator[bytes]:
            yield from file_chunks(source)
            after = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns
            ):
                raise ArtifactIntegrityError(f"File changed while being captured: {path.name}")

        receipt = store.put(BlobPut(size_bytes=before.st_size), stable_chunks(), access)
    if not receipt.verified:
        raise ArtifactIntegrityError(f"Storage did not verify {path.name}")
    return receipt.ref


@dataclass(frozen=True, slots=True)
class BashObservation:
    provenance_level: ExecutionProvenance
    run_dir: Path | None = None
    argv: tuple[str, ...] = ()
    exit_code: int | None = None
    pid: int | None = None
    process_start_time: float | None = None
    process_ids: tuple[int, ...] = ()
    observe_only: bool = True
    metrics: Mapping[str, int | float] = field(default_factory=dict)
    artifacts: Mapping[str, ArtifactRef] = field(default_factory=dict)
    stdout_path: Path | None = None
    stderr_path: Path | None = None
    diagnostics: tuple[str, ...] = ()
    boot_id: str | None = None
    accelerator_count: int = 0
    external_artifacts: tuple[dict, ...] = ()

    @property
    def measurement_validity(self) -> MeasurementValidity:
        return (MeasurementValidity.UNVERIFIED_SELF_REPORTED if self.metrics
                else MeasurementValidity.NOT_MEASURED)

    def wire(self) -> dict[str, object]:
        return {
            "provenance_level": self.provenance_level,
            "run_dir": str(self.run_dir) if self.run_dir else None,
            "argv": self.argv, "exit_code": self.exit_code, "pid": self.pid,
            "process_start_time": self.process_start_time, "process_ids": self.process_ids,
            "boot_id": self.boot_id, "observed_accelerator_count": self.accelerator_count,
            "external_artifacts": self.external_artifacts,
            "observe_only": self.observe_only, "metrics": self.metrics, "artifacts": self.artifacts,
            "stdout_path": str(self.stdout_path) if self.stdout_path else None,
            "stderr_path": str(self.stderr_path) if self.stderr_path else None,
            "diagnostics": self.diagnostics, "measurement_validity": self.measurement_validity,
        }


def _finite_metric(value: object) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def _collect(
    root: Path, store: ArtifactStore, access: AccessContext, diagnostics: list[str],
    *, extra: Sequence[str] = (), metrics_file: str | None, max_artifact_bytes: int, external: list[dict],
) -> tuple[Mapping[str, int | float], Mapping[str, ArtifactRef]]:
    metrics: dict[str, int | float] = {}
    refs: dict[str, ArtifactRef] = {}
    try:
        name = metrics_file or (
            "metrics.json" if (root / "metrics.json").exists()
            else "PROGRESS.json" if (root / "PROGRESS.json").exists()
            else "FIT_COMPLETE.json"
        )
        metrics_path = contained_path(root, name)
        raw_ref = ingest_file(metrics_path, store, access, max_bytes=_JSON_LIMIT)
        with store.open(raw_ref, None, access) as source:
            data = source.read(_JSON_LIMIT + 1)
        row = _parse_json(data, name)
        if not isinstance(row, dict):
            raise ValueError("metrics.json must contain a JSON object")
        for key, value in row.items():
            if _finite_metric(value):
                metrics[key] = value
            else:
                diagnostics.append(f"Ignored invalid metric {key!r}")
        refs[name] = raw_ref
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError, ProtocolError) as exc:
        diagnostics.append(f"Could not read metrics.json: {exc}")

    def capture(path: Path) -> None:
        member = path.relative_to(root).as_posix()
        try:
            info = path.lstat()
            if info.st_size > max_artifact_bytes:
                external.append({"path": member, "size_bytes": info.st_size, "mtime_ns": info.st_mtime_ns,
                                 "skipped_reason": "exceeds_cas_limit"})
                return
            refs[member] = ingest_file(path, store, access, max_bytes=max_artifact_bytes)
        except (OSError, ValueError, ProtocolError) as exc:
            diagnostics.append(f"Could not capture {member}: {exc}")

    weights = sorted(item.name for item in root.glob("*.pt"))
    for name in dict.fromkeys(("stdout.log", "stderr.log", "prod_train.log", "artifacts", "checkpoints",
                               *weights, *extra)):
        try:
            if not isinstance(name, str) or name in {"", "."}:
                raise ValueError("Evidence entries must name files or subdirectories")
            path = contained_path(root, name)
            if path == root or not path.exists():
                continue
            if path.is_dir():
                for member, is_dir in tree_entries(path):
                    if not is_dir:
                        capture(member)
            else:
                capture(path)
        except (OSError, ValueError, RecursionError, ProtocolError) as exc:
            diagnostics.append(f"Could not inspect {name!r}: {exc}")
    return MappingProxyType(metrics), MappingProxyType(refs)


def run_command(
    argv: Sequence[str], cwd: Path, env: Mapping[str, str], stdout: Path, stderr: Path,
    *, timeout_s: float | None = None,
) -> tuple[int, bool]:
    """Run a detached stage with process-group cleanup."""
    with (
        stdout.open("xb") as out,
        stderr.open("xb") as err,
        subprocess.Popen(tuple(argv), cwd=cwd, env=env, stdout=out, stderr=err, start_new_session=True) as process,
    ):
        try:
            return process.wait(timeout=timeout_s), False
        except subprocess.TimeoutExpired:
            return _kill_group(process), True
        except KeyboardInterrupt:
            _kill_group(process)
            raise


def _kill_group(process: subprocess.Popen) -> int:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    return process.wait()


def _run_supervised_command(
    argv: Sequence[str], cwd: Path, env: Mapping[str, str], stdout: Path, stderr: Path,
    *, timeout_s: float | None = None,
) -> tuple[int, bool]:
    """Run a command under native process-tree custody before collecting its output."""
    from looplab.adapters.compute.local_process import _BOOTSTRAP
    from looplab.protocol.scratch import scratch_tempdir

    with scratch_tempdir(prefix="looplab-wrap-") as directory, stdout.open("xb") as out, stderr.open("xb") as err:
        result = Path(directory) / "stage.result"
        bootstrap = Path(__file__).resolve().parents[2]
        config = {"argv": tuple(argv), "cwd": str(cwd), "timeout_s": timeout_s, "grace_s": 0.2}
        with subprocess.Popen(
            (sys.executable, "-c", _BOOTSTRAP, str(bootstrap), str(result)),
            env=env, stdin=subprocess.PIPE, stdout=out, stderr=err, start_new_session=True,
        ) as process:
            try:
                process.communicate(canonical_json(config) + b"\n")
            except KeyboardInterrupt:
                result.with_suffix(".cancel").touch()
                process.wait()
                raise
        if not result.is_file():
            raise OSError("The process supervisor did not confirm termination")
        outcome = json.loads(result.read_bytes())
        if outcome.get("never_spawned"):
            raise OSError("The command did not start")
        return int(outcome.get("exit_code", 1)), bool(outcome.get("timed_out", False))


def _collection_options(metrics_file: str | None, max_artifact_bytes: int) -> None:
    if metrics_file is not None and (not metrics_file or Path(metrics_file).name != metrics_file
                                     or metrics_file in {".", ".."}):
        raise ValueError("Metrics file must be a plain filename")
    if type(max_artifact_bytes) is not int or max_artifact_bytes < 0:
        raise ValueError("Artifact limit must be nonnegative")


def wrap_command(
    argv: Sequence[str], run_dir: str | os.PathLike[str], *, cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str | None] | None = None, store: ArtifactStore | None = None,
    access: AccessContext = _LOCAL_ACCESS, timeout_s: float | None = None,
    metrics_file: str | None = None, max_artifact_bytes: int = 32 * 1024**2,
) -> BashObservation:
    """Run an ordinary command with scoped output paths and record observed evidence."""
    _collection_options(metrics_file, max_artifact_bytes)
    if not argv or isinstance(argv, str):
        raise ValueError("wrap requires a command argument vector")
    root = Path(run_dir).absolute()
    root.mkdir(parents=True, exist_ok=False)
    root = root.resolve()
    stage_dir = root / "stage"
    stage_dir.mkdir()
    for name in ("artifacts", "checkpoints"):
        (root / name).mkdir()
    store = store if store is not None else LocalCASArtifactStore(root / "storage")
    stdout, stderr = root / "stdout.log", root / "stderr.log"
    command_env = dict(os.environ)
    for key, value in (env or {}).items():
        if value is None:
            command_env.pop(key, None)
        else:
            command_env[key] = value
    for key in ("LOOPLAB_STAGE_ID", "LOOPLAB_STAGE_CACHE_KEY", "LOOPLAB_STAGE_INPUTS",
                "LOOPLAB_RESUME_FROM_CHECKPOINT"):
        command_env.pop(key, None)
    command_env.update(LOOPLAB_RUN_DIR=str(root), LOOPLAB_STAGE_DIR=str(stage_dir),
                       LOOPLAB_OUT_DIR=str(root / "artifacts"),
                       LOOPLAB_METRICS_PATH=str(root / (metrics_file or "metrics.json")))
    diagnostics: list[str] = []
    try:
        exit_code, timed_out = _run_supervised_command(
            argv, Path(cwd or Path.cwd()), command_env, stdout, stderr, timeout_s=timeout_s,
        )
        if timed_out:
            diagnostics.append("Command exceeded its deadline")
    except OSError as exc:
        exit_code = None
        diagnostics.append(f"Could not launch or observe the command: {exc}")
    external = []
    metrics, artifacts = _collect(root, store, access, diagnostics, extra=("stage/artifacts", "stage/checkpoints"),
                                  metrics_file=metrics_file, max_artifact_bytes=max_artifact_bytes, external=external)
    result = BashObservation(ExecutionProvenance.WRAPPED_OBSERVED, root, tuple(argv), exit_code,
                             observe_only=False, metrics=metrics, artifacts=artifacts,
                             external_artifacts=tuple(external),
                             stdout_path=stdout, stderr_path=stderr, diagnostics=tuple(diagnostics))
    atomic_file(root / "observation.json", (canonical_json(result.wire()),))
    return result


def _pid_location(pid: int, diagnostics: list[str]) -> tuple[Path | None, float | None, tuple[int, ...]]:
    try:
        import psutil
    except ImportError:
        diagnostics.append("Live PID inspection requires psutil")
        return None, None, ()
    try:
        process = psutil.Process(pid)
        started = process.create_time()
        try:
            children = tuple(sorted(child.pid for child in process.children(recursive=True)))
        except (OSError, psutil.AccessDenied) as exc:
            children = ()
            diagnostics.append(f"Could not inspect children of PID {pid}: {exc}")
        process_ids = (pid, *children)
        try:
            reported = process.environ().get("LOOPLAB_RUN_DIR")
        except (OSError, psutil.AccessDenied):
            reported = None
        try:
            root = Path(reported) if reported and Path(reported).is_absolute() else Path(process.cwd())
        except (OSError, psutil.AccessDenied) as exc:
            root = None
            diagnostics.append(f"Could not inspect the directory for PID {pid}: {exc}")
        if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
            raise psutil.NoSuchProcess(pid)
        return root, started, process_ids
    except (OSError, ValueError, psutil.Error) as exc:
        diagnostics.append(f"Could not identify a live process directory for PID {pid}: {exc}")
        return None, None, ()


def adopt_run(
    target: str | os.PathLike[str] | int, *, store: ArtifactStore | None = None,
    access: AccessContext = _LOCAL_ACCESS,
    completed_process_dirs: Mapping[int, str | os.PathLike[str]] | None = None,
    run_dir: Path | None = None, metrics_file: str | None = None, max_artifact_bytes: int = 32 * 1024**2,
    device_provider=None,
) -> BashObservation:
    """Read an unmanaged source or ready manifest. A PID grants observation only."""
    diagnostics: list[str] = []
    from looplab.adapters.compute.accelerators import NvidiaGPUProvider
    from looplab.adapters.compute.local_process import _boot_id

    _collection_options(metrics_file, max_artifact_bytes)
    external = []
    count = 0
    pid = target if type(target) is int else None
    started, process_ids = None, ()
    root: Path | None = None
    metrics: Mapping[str, int | float] = MappingProxyType({})
    artifacts: Mapping[str, ArtifactRef] = MappingProxyType({})
    extra: Sequence[str] = ()
    try:
        if pid is None and isinstance(target, str) and target.isascii() and target.isdecimal():
            pid = int(target)
        if pid is not None:
            location, started, process_ids = _pid_location(pid, diagnostics)
            if started is not None:
                if run_dir is not None:
                    location = Path(run_dir)
                provider = device_provider or NvidiaGPUProvider()
                count = sum(bool(set(device.external_pids).intersection(process_ids)) for device in provider.devices())
            if location is None and completed_process_dirs and pid in completed_process_dirs:
                location = Path(completed_process_dirs[pid])
        else:
            location = Path(target)
            if location.name.endswith(".ready.json"):
                ready = read_json(location)
                if not isinstance(ready, dict) or not isinstance(ready.get("artifacts", []), list):
                    raise ValueError("Invalid ready manifest")
                extra = ready.get("artifacts", [])
                location = contained_path(location.parent.resolve(), ready.get("run_dir", "."))
        if location is not None:
            root = location.resolve(strict=True)
            if not root.is_dir():
                raise NotADirectoryError(root)
            if store is None:
                # The adopted run's directory stays read-only even when it contains invalid evidence.
                store = LocalCASArtifactStore(Path.cwd() / ".looplab" / "adopted-artifacts")
            metrics, artifacts = _collect(root, store, access, diagnostics, extra=extra, external=external,
                                          metrics_file=metrics_file, max_artifact_bytes=max_artifact_bytes)
    except (OSError, ValueError, TypeError, RecursionError, ProtocolError) as exc:
        diagnostics.append(f"Could not reconcile the unmanaged run: {exc}")
    return BashObservation(ExecutionProvenance.UNMANAGED_ADOPTED, root, pid=pid,
                           process_start_time=started, process_ids=process_ids, accelerator_count=count,
                           boot_id=_boot_id() if pid is not None else None, external_artifacts=tuple(external),
                           metrics=metrics, artifacts=artifacts, diagnostics=tuple(diagnostics))


def _wrap_cli(options: argparse.Namespace) -> int:
    """Run an ordinary command and propagate its shell exit status."""
    command = options.argv[1:] if options.argv[:1] == ["--"] else options.argv
    result = wrap_command(command, options.run_dir or Path(".looplab/runs") / uuid4().hex, cwd=options.cwd)
    print(canonical_json(result.wire()).decode())
    if result.exit_code is None:
        return 1
    return 128 - result.exit_code if result.exit_code < 0 else result.exit_code


def _adopt_cli(options: argparse.Namespace) -> int:
    """Print the evidence observed at an unmanaged run location."""
    result = adopt_run(options.target, store=LocalCASArtifactStore(options.store))
    print(canonical_json(result.wire()).decode())
    return 0 if result.run_dir and result.run_dir.is_dir() else 1


def _stage_execution_cli(options: argparse.Namespace) -> int:
    """Bind the stage inputs and print the ordered execution receipts."""
    from .stage_dag import StageDAG

    run_dir = options.run_dir or Path(".looplab/runs") / uuid4().hex
    dag = StageDAG.from_yaml(options.stages, cache_dir=options.cache_dir)
    env: dict[str, str] = {}
    for declaration in options.env:
        name, separator, value = declaration.partition("=")
        if not name or not separator and name not in os.environ:
            raise ValueError(f"No value was provided for environment variable {name!r}")
        env[name] = value if separator else os.environ[name]
    inputs: dict[str, ArtifactRef] = {}
    for declaration in options.input:
        name, separator, digest = declaration.partition("=")
        if not name or not separator:
            raise ValueError("An input binding must use REF=SHA256")
        inputs[name] = ArtifactRef(require_digest(digest))
    runs = dag.run(
        options.workspace, run_dir, env=env, input_artifacts=inputs, resume_of=options.resume_of,
        resume_from=options.resume_from, resume_from_checkpoint=options.resume_from_checkpoint,
    )
    print(canonical_json({key: value.wire() for key, value in runs.items()}).decode())
    return int(any(run.state.value == "FAILED" for run in runs.values()))


def _stage_marker_cli(options: argparse.Namespace) -> int:
    """Publish a cooperative shell marker and print its receipt."""
    from .stage_dag import stage_begin, stage_checkpoint, stage_done

    if options.action == "begin":
        result = stage_begin(options.stage_id)
    elif options.action == "checkpoint":
        checkpoint = stage_checkpoint(
            options.path, step=options.step, metadata=json.loads(options.meta), stage_id=options.stage_id,
        )
        result = {"checkpoint_sha256": checkpoint.sha256}
    else:
        result = stage_done(options.stage_id, outputs=options.outputs)
    print(canonical_json(result).decode())
    return 0


def _runtime_parser() -> argparse.ArgumentParser:
    """Register local runtime commands and their handlers."""
    parser = argparse.ArgumentParser(prog="ll")
    commands = parser.add_subparsers(dest="command", required=True)
    wrap = commands.add_parser("wrap")
    wrap.set_defaults(handler=_wrap_cli)
    wrap.add_argument("--run-dir", type=Path)
    wrap.add_argument("--cwd", type=Path)
    wrap.add_argument("argv", nargs=argparse.REMAINDER)
    adopt = commands.add_parser("adopt")
    adopt.set_defaults(handler=_adopt_cli)
    adopt.add_argument("target")
    adopt.add_argument("--store", type=Path, default=Path(".looplab/adopted-artifacts"))
    execute = argparse.ArgumentParser(add_help=False)
    execute.add_argument("--stages", type=Path, required=True)
    execute.add_argument("--workspace", type=Path, default=Path.cwd())
    execute.add_argument("--run-dir", type=Path)
    execute.add_argument("--cache-dir", type=Path, default=Path(".looplab/stage-cache"))
    execute.add_argument("--env", action="append", default=[], metavar="NAME[=VALUE]")
    execute.add_argument("--input", action="append", default=[], metavar="REF=SHA256")
    execute.add_argument("--resume-of")
    execute.add_argument("--resume-from")
    execute.add_argument("--resume-from-checkpoint", type=Path)
    commands.add_parser("submit", parents=[execute]).set_defaults(handler=_stage_execution_cli)
    stage = commands.add_parser("stage").add_subparsers(dest="action", required=True)
    stage.add_parser("run", parents=[execute]).set_defaults(handler=_stage_execution_cli)
    begin = stage.add_parser("begin")
    begin.set_defaults(handler=_stage_marker_cli)
    begin.add_argument("stage_id")
    checkpoint = stage.add_parser("checkpoint")
    checkpoint.set_defaults(handler=_stage_marker_cli)
    checkpoint.add_argument("path")
    checkpoint.add_argument("--step", type=int, required=True)
    checkpoint.add_argument("--meta", default="{}")
    checkpoint.add_argument("--stage-id")
    done = stage.add_parser("done")
    done.set_defaults(handler=_stage_marker_cli)
    done.add_argument("stage_id")
    done.add_argument("--outputs", type=Path, required=True)
    return parser


def runtime_cli(argv: Sequence[str] | None = None) -> int:
    """CLI entry and mounting point for local FreeHand operations."""
    options = _runtime_parser().parse_args(argv)
    try:
        return options.handler(options)
    except (OSError, ValueError, ProtocolError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(runtime_cli())
