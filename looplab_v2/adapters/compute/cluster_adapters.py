"""Reference adapters for native schedulers and the remote POSIX runner."""

from __future__ import annotations

from abc import ABC, abstractmethod
import json
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import ceil, isfinite
from pathlib import Path
from typing import Protocol

from looplab_v2.protocol.dto import (
    CancelReceipt, ComputeCapabilities, ExecutionFence, ExecutionGrant, ExecutionLookup,
    ExecutionObservation, ExecutionRef, LaunchReceipt, ReleaseProof, ReservationRef,
    ResourceSpec, StageState, canonical_json, content_digest,
)
from looplab_v2.protocol.errors import ErrorCode, ProtocolError

from .accelerators import AcceleratorVendor
from .allocator import GangResourceAllocator, _requirements
from .local_process import _Custody, _TERMINAL, _check_grant, _read, _unknown, _write


@dataclass(frozen=True, slots=True)
class SchedulerCommand:
    argv: tuple[str, ...]
    stdin: str | None = None


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class CommandExecutor(Protocol):
    def __call__(self, command: SchedulerCommand) -> CommandResult: ...


@dataclass(frozen=True, slots=True)
class SubprocessExecutor:
    timeout_s: float = 30

    def __post_init__(self) -> None:
        if not isfinite(self.timeout_s) or self.timeout_s <= 0:
            raise ValueError("Scheduler command timeout must be positive and finite")

    def __call__(self, command: SchedulerCommand) -> CommandResult:
        result = subprocess.run(command.argv, input=command.stdin, capture_output=True, text=True,
                                timeout=self.timeout_s, check=False)
        return CommandResult(result.returncode, result.stdout, result.stderr)


@dataclass(frozen=True, slots=True)
class _JobStatus:
    state: StageState
    exit_code: int | None = None


_UNKNOWN = _JobStatus(StageState.UNKNOWN)
_STARTING = _JobStatus(StageState.STARTING)
_RUNNING = _JobStatus(StageState.RUNNING)


def _unsupported(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, message)


class _SchedulerBackend(ABC):
    name: str
    vendors: tuple[AcceleratorVendor, ...]

    def __init__(
        self, state_dir: str | Path, endpoint: tuple, *, executor: CommandExecutor | None = None,
        allocator: GangResourceAllocator | None = None, store_incarnation: Callable[[], str] | None = None,
    ) -> None:
        self._endpoint = f"{self.name}:" + content_digest(endpoint)
        self._custody = _Custody(Path(state_dir) / self._endpoint.replace(":", "-"))
        self._runner_id = self._endpoint + ":" + content_digest(str(self._custody.path))
        self._executor = executor if executor is not None else SubprocessExecutor()
        self._allocator = allocator
        self._store_incarnation = store_incarnation

    def capabilities(self) -> ComputeCapabilities:
        return ComputeCapabilities((self.name,), self.vendors,
                                   ("render_launch", "scheduler_poll", "durable_custody", "cancel"))

    @abstractmethod
    def render_launch(self, grant: ExecutionGrant) -> SchedulerCommand:
        """Render the scheduler request without making a network call."""

    @abstractmethod
    def _parse_launch(self, stdout: str, name: str) -> str:
        """Extract the native ID of an admitted job."""

    @abstractmethod
    def _find(self, name: str) -> str | None:
        """Look up a job whose submission reply was lost."""

    @abstractmethod
    def _poll(self, native: str, name: str) -> _JobStatus:
        """Read the status of the identified job."""

    @abstractmethod
    def _render_cancel(self, native: str) -> SchedulerCommand:
        """Construct a cancellation request for a verified native job."""

    def _fence(self, invocation: str, fence: ExecutionFence) -> None:
        if self._store_incarnation is not None and fence.store_incarnation_id != self._store_incarnation():
            raise _unknown("The execution fence belongs to a prior store incarnation")
        if self._allocator is not None:
            self._allocator.validate_fence(invocation, fence)

    @staticmethod
    def _job_name(digest: str) -> str:
        return "looplab-" + digest[:40]

    def _execute(self, command: SchedulerCommand) -> str:
        try:
            result = self._executor(command)
        except (OSError, subprocess.SubprocessError) as exc:
            raise _unknown("Scheduler command could not be confirmed") from exc
        if result.returncode:
            raise _unknown("Scheduler command did not return a confirmed result")
        return result.stdout

    def _bind(self, record: dict, invocation: str, fence: ExecutionFence) -> None:
        if self._allocator is not None:
            self._allocator.bind_execution(ReservationRef(**record["reservation"]), invocation, fence,
                                           ResourceSpec(**record["resources"]), runner_id=self._runner_id)

    def _mark(self, record: dict, lookup: ExecutionLookup, unknown: bool) -> None:
        if self._allocator is not None:
            self._allocator.mark_unknown(ReservationRef(**record["reservation"]), lookup.invocation_key,
                                         lookup.fence, unknown)

    def launch(self, grant: ExecutionGrant) -> LaunchReceipt:
        _check_grant(grant)
        self._fence(grant.invocation_key, grant.fence)
        with self._custody.locked(grant.invocation_key) as path:
            digest = content_digest(grant)
            previous = _read(path)
            if previous is not None:
                if previous["digest"] != digest or not previous.get("native"):
                    raise _unknown("Scheduler launch requires reconciliation before redelivery")
                return LaunchReceipt(ExecutionRef(grant.invocation_key, previous["native"], self._endpoint),
                                     grant.fence)
            command = self.render_launch(grant)
            record = {"digest": digest, "fence": json.loads(canonical_json(grant.fence)),
                      "reservation": json.loads(canonical_json(grant.reservation)),
                      "resources": json.loads(canonical_json(grant.stage.resources))}
            _write(path, record)
            try:
                self._bind(record, grant.invocation_key, grant.fence)
            except ProtocolError:
                path.unlink()
                raise
            self._fence(grant.invocation_key, grant.fence)
            record["submitting"] = True
            _write(path, record)
            native = self._parse_launch(self._execute(command), self._job_name(digest))
            _write(path, {**record, "native": native})
            return LaunchReceipt(ExecutionRef(grant.invocation_key, native, self._endpoint), grant.fence)

    def _checked(self, path: Path, lookup: ExecutionLookup) -> dict | None:
        record = _read(path)
        if record is not None and ExecutionFence(**record["fence"]) != lookup.fence:
            raise _unknown("Scheduler execution fence does not hold this invocation")
        if lookup.native_ref is not None and (lookup.native_ref.invocation_key != lookup.invocation_key or (
            lookup.native_ref.boot_id != self._endpoint
            or record is not None and record.get("native") not in (None, lookup.native_ref.native_id)
        )):
            raise _unknown("Scheduler execution identity does not hold this invocation")
        return record

    def _observe(
        self, path: Path, lookup: ExecutionLookup, record: dict | None, *, announce_unknown: bool,
    ) -> ExecutionObservation:
        key, fence = lookup.invocation_key, lookup.fence
        if record is None:
            return ExecutionObservation(key, fence, StageState.UNKNOWN)
        if "terminal" in record:
            state, exit_code, absent = record["terminal"]
            ref = ExecutionRef(key, record["native"], self._endpoint) if record.get("native") else None
            proof = ReleaseProof(key, fence, f"{self.name}:" + content_digest((ref, key, fence, record["terminal"])),
                                 tree_terminated=not absent, never_spawned=absent)
            return ExecutionObservation(key, fence, StageState(state), ref, exit_code, release_proof=proof)
        if not record.get("submitting"):
            self._bind(record, key, fence)
            if announce_unknown and not record.get("unknown_observed"):
                self._mark(record, lookup, True)
                _write(path, {**record, "unknown_observed": True})
                return ExecutionObservation(key, fence, StageState.UNKNOWN)
            record = {**record, "terminal": (StageState.CRASHED, None, True)}
            _write(path, record)
            return self._observe(path, lookup, record, announce_unknown=announce_unknown)
        name = self._job_name(record["digest"])
        native = record.get("native")
        try:
            if native is None:
                native = self._find(name)
                if native is not None:
                    if lookup.native_ref is not None and lookup.native_ref.native_id != native:
                        self._mark(record, lookup, True)
                        return ExecutionObservation(key, fence, StageState.UNKNOWN)
                    record = {**record, "native": native}
                    _write(path, record)
            state = self._poll(native, name) if native else _UNKNOWN
        except ProtocolError as exc:
            if exc.code != ErrorCode.EXECUTION_UNKNOWN:
                raise
            state = _UNKNOWN
        ref = ExecutionRef(key, native, self._endpoint) if native else None
        if state.state not in _TERMINAL:
            self._mark(record, lookup, state.state == StageState.UNKNOWN)
            return ExecutionObservation(key, fence, state.state, ref)
        if state.state == StageState.SUCCEEDED and state.exit_code != 0:
            self._mark(record, lookup, True)
            return ExecutionObservation(key, fence, StageState.UNKNOWN, ref)
        record = {**record, "terminal": (state.state, state.exit_code, False)}
        _write(path, record)
        return self._observe(path, lookup, record, announce_unknown=announce_unknown)

    def reconcile(self, lookup: ExecutionLookup) -> ExecutionObservation:
        self._fence(lookup.invocation_key, lookup.fence)
        with self._custody.locked(lookup.invocation_key) as path:
            return self._observe(path, lookup, self._checked(path, lookup), announce_unknown=True)

    def cancel(self, target: ExecutionRef, fence: ExecutionFence) -> CancelReceipt:
        lookup = ExecutionLookup(target.invocation_key, fence, target)
        self._fence(lookup.invocation_key, fence)
        with self._custody.locked(target.invocation_key) as path:
            record = self._checked(path, lookup)
            initial = self._observe(path, lookup, record, announce_unknown=False)
            if initial.release_proof:
                return CancelReceipt(True, termination_confirmed=True, evidence_ref=initial.release_proof.evidence_ref)
            if record is None or initial.state == StageState.UNKNOWN or initial.ref != target:
                return CancelReceipt(True)
            try:
                self._execute(self._render_cancel(target.native_id))
            except ProtocolError as exc:
                if exc.code != ErrorCode.EXECUTION_UNKNOWN:
                    raise
                return CancelReceipt(True)
            final = self._observe(path, lookup, _read(path), announce_unknown=False)
            proof = final.release_proof
            return CancelReceipt(True, True, proof is not None,
                                 evidence_ref=proof.evidence_ref if proof else None)


class SlurmComputeBackend(_SchedulerBackend):
    name = "slurm"
    vendors = (AcceleratorVendor.CPU, AcceleratorVendor.NVIDIA_GPU, AcceleratorVendor.AMD_ROCM)

    def __init__(
        self, state_dir: str | Path, *, partition: str | None = None, cluster: str | None = None,
        gpu_types: Mapping[str, str] | None = None, executor: CommandExecutor | None = None,
        allocator: GangResourceAllocator | None = None, store_incarnation: Callable[[], str] | None = None,
    ) -> None:
        self.partition = partition
        self.cluster = cluster
        self.gpu_types = dict(gpu_types or {})
        super().__init__(state_dir, (cluster,), executor=executor, allocator=allocator,
                         store_incarnation=store_incarnation)

    def _command(self, program: str, *argv: str) -> SchedulerCommand:
        cluster = (f"--clusters={self.cluster}",) if self.cluster else ()
        return SchedulerCommand((program, *cluster, *argv))

    def render_launch(self, grant: ExecutionGrant) -> SchedulerCommand:
        _check_grant(grant)
        stage, request = grant.stage, grant.stage.resources
        needs = _requirements(request)
        if needs.vendor not in (None, *self.vendors) or request.tpu_slice:
            raise _unsupported("The Slurm adapter requires a configured CPU or GPU partition")
        argv = ["--parsable", "--no-requeue", f"--job-name={self._job_name(content_digest(grant))}",
                f"--chdir={stage.cwd}", f"--cpus-per-task={max(1, request.cpu_cores)}"]
        if partition := request.slurm_partition or self.partition:
            argv.append(f"--partition={partition}")
        if request.ram_mib:
            argv.append(f"--mem={request.ram_mib}M")
        if request.exclusive:
            argv.append("--exclusive")
        if stage.timeout_s is not None:
            argv.append(f"--time={ceil(stage.timeout_s / 60)}")
        if needs.count:
            gpu_type = self.gpu_types.get(str(needs.vendor), "")
            if request.accelerator_memory_mib and not (request.accelerator_model or gpu_type):
                raise _unsupported("Configure a Slurm GRES type matching the requested device memory")
            if needs.vendor == AcceleratorVendor.AMD_ROCM and not (gpu_type or request.accelerator_model):
                raise _unsupported("Configure a Slurm GRES type for ROCm")
            gpu_type = request.accelerator_model or gpu_type
            if gpu_type and not re.fullmatch(r"[a-zA-Z0-9_.-]+", gpu_type):
                raise _unsupported("Slurm requires a valid GRES type")
            if len(set(needs.groups)) > 1:
                raise _unsupported("Slurm reference gangs require equal GPU counts per node")
            nodes = len(needs.groups) or 1
            gpus = needs.count // nodes
            gres = f"{gpu_type}:{gpus}" if gpu_type else str(gpus)
            argv.extend((f"--nodes={nodes}", f"--gpus-per-node={gres}"))
        return self._command("sbatch", *argv, "--wrap=exec " + shlex.join(stage.argv))

    def _parse_launch(self, stdout: str, name: str) -> str:
        job, _, cluster = stdout.strip().partition(";")
        if not job.isdecimal() or cluster and self.cluster and self.cluster != cluster or (
            cluster and not re.fullmatch(r"[a-zA-Z0-9_.-]+", cluster)
        ):
            raise _unknown("Slurm did not return a usable job ID")
        cluster = cluster or self.cluster
        return f"{job};{cluster}" if cluster else job

    def _job_command(self, program: str, native: str, *argv: str) -> SchedulerCommand:
        job, _, cluster = native.partition(";")
        if not job.isdecimal() or (cluster and not re.fullmatch(r"[a-zA-Z0-9_.-]+", cluster)):
            raise _unknown("Slurm job ID is invalid")
        selected = self.cluster or cluster
        prefix = (f"--clusters={selected}",) if selected else ()
        return SchedulerCommand((program, *prefix, *argv, job))

    def _find(self, name: str) -> str | None:
        stdout = self._execute(self._command("squeue", "--noheader", f"--name={name}", "--format=%i|%j"))
        if not stdout.strip():
            stdout = self._execute(self._command(
                "sacct", "--noheader", "--parsable2", "--allocations", "--starttime=now-7days",
                f"--job-name={name}", "--format=JobIDRaw,JobName%64",
            ))
        matches = [job for line in stdout.splitlines() if "|" in line
                   for job, actual in (line.strip().split("|", 1),)
                   if actual == name and job.isdecimal()]
        if len(matches) == 1:
            return f"{matches[0]};{self.cluster}" if self.cluster else matches[0]
        return None

    def _poll(self, native: str, name: str) -> _JobStatus:
        # squeue reports COMPLETING while epilogs and allocation cleanup are still running.
        job, _, cluster = native.partition(";")
        selected = self.cluster or cluster
        prefix = (f"--clusters={selected}",) if selected else ()
        live = self._execute(SchedulerCommand(("squeue", *prefix, "--noheader",
                                               f"--name={name}", "--format=%i|%j|%T")))
        for line in live.splitlines():
            fields = line.strip().split("|")
            if len(fields) != 3:
                continue
            job_id, actual, state = fields
            if job_id == job and actual == name:
                if state in {"PENDING", "CONFIGURING", "REQUEUED"}:
                    return _STARTING
                return _RUNNING if state in {"RUNNING", "COMPLETING", "SUSPENDED", "SIGNALING"} else _UNKNOWN
        history = self._execute(self._job_command(
            "sacct", native, "--noheader", "--parsable2", "--allocations",
            "--format=JobName%64,State%32,ExitCode", "--jobs",
        ))
        for line in history.splitlines():
            fields = line.strip().split("|")
            if len(fields) != 3 or fields[0] != name:
                continue
            state = fields[1].split()[0].rstrip("+") if fields[1] else ""
            raw_exit, _, sig = fields[2].partition(":")
            if not raw_exit.isdecimal() or not sig.isdecimal():
                return _UNKNOWN
            code = -int(sig) if int(sig) else int(raw_exit)
            if state == "COMPLETED" and code == 0:
                return _JobStatus(StageState.SUCCEEDED, 0)
            if state == "CANCELLED":
                return _JobStatus(StageState.CANCELLED, code)
            if state in {"FAILED", "TIMEOUT", "OUT_OF_MEMORY", "NODE_FAIL", "BOOT_FAIL",
                          "DEADLINE", "PREEMPTED", "REVOKED", "SPECIAL_EXIT"}:
                return _JobStatus(StageState.FAILED, code)
        return _UNKNOWN

    def _render_cancel(self, native: str) -> SchedulerCommand:
        return self._job_command("scancel", native)


class KubernetesComputeBackend(_SchedulerBackend):
    name = "kubernetes"
    vendors = tuple(AcceleratorVendor)

    def __init__(
        self, state_dir: str | Path, *, image: str, namespace: str = "default", context: str | None = None,
        node_selector: Mapping[str, str] | None = None, tpu_resource: str = "google.com/tpu",
        executor: CommandExecutor | None = None, allocator: GangResourceAllocator | None = None,
        store_incarnation: Callable[[], str] | None = None,
    ) -> None:
        if not image or not namespace or not tpu_resource:
            raise ValueError("Kubernetes requires a namespace, image, and TPU resource name")
        self.image = image
        self.namespace = namespace
        self.context = context
        self.node_selector = dict(node_selector or {})
        self.tpu_resource = tpu_resource
        super().__init__(state_dir, (namespace, context), executor=executor, allocator=allocator,
                         store_incarnation=store_incarnation)

    def _command(self, *argv: str, stdin: str | None = None) -> SchedulerCommand:
        context = (f"--context={self.context}",) if self.context else ()
        return SchedulerCommand(("kubectl", f"--namespace={self.namespace}", *context, *argv), stdin)

    def render_launch(self, grant: ExecutionGrant) -> SchedulerCommand:
        _check_grant(grant)
        stage, request = grant.stage, grant.stage.resources
        needs = _requirements(request)
        if len(needs.groups) > 1 or request.exclusive or request.slurm_partition:
            raise _unsupported("A Kubernetes reference Job runs a single pod without node exclusivity")
        if (request.accelerator_model or request.tpu_slice or request.accelerator_memory_mib) and not self.node_selector:
            raise _unsupported("Configure a Kubernetes node selector for the requested accelerator hardware")
        resources = {"cpu": str(request.cpu_cores)}
        if request.ram_mib:
            resources["memory"] = f"{request.ram_mib}Mi"
        if needs.count:
            vendor = needs.vendor or AcceleratorVendor.NVIDIA_GPU
            resource_keys = {AcceleratorVendor.NVIDIA_GPU: "nvidia.com/gpu",
                             AcceleratorVendor.AMD_ROCM: "amd.com/gpu",
                             AcceleratorVendor.GOOGLE_TPU: self.tpu_resource}
            resources[resource_keys[vendor]] = str(needs.count)
        name = self._job_name(content_digest(grant))
        container = {"name": "stage", "image": self.image, "command": list(stage.argv),
                     "resources": {"requests": resources, "limits": resources}}
        if stage.cwd != ".":
            container["workingDir"] = stage.cwd
        spec = {"backoffLimit": 0, "template": {"spec": {"restartPolicy": "Never",
                "nodeSelector": self.node_selector, "containers": [container]}}}
        if stage.timeout_s is not None:
            spec["activeDeadlineSeconds"] = ceil(stage.timeout_s)
        manifest = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name}, "spec": spec}
        return self._command("create", "-f", "-", "-o", "json", stdin=canonical_json(manifest).decode())

    @staticmethod
    def _document(stdout: str) -> dict:
        try:
            result = json.loads(stdout)
        except ValueError as exc:
            raise _unknown("Kubernetes response is not a JSON object") from exc
        if not isinstance(result, dict):
            raise _unknown("Kubernetes response is not a JSON object")
        return result

    def _parse_launch(self, stdout: str, name: str) -> str:
        metadata = self._document(stdout).get("metadata", {})
        if not isinstance(metadata, dict):
            raise _unknown("Kubernetes did not return usable Job metadata")
        uid = metadata.get("uid")
        if metadata.get("name") != name or not isinstance(uid, str) or not re.fullmatch(r"[a-zA-Z0-9-]+", uid):
            raise _unknown("Kubernetes did not return a usable Job identity")
        return f"{name}/{uid}"

    def _find(self, name: str) -> str | None:
        output = self._execute(self._command("get", "job", name, "--ignore-not-found", "-o", "json"))
        return self._parse_launch(output, name) if output.strip() else None

    def _poll(self, native: str, name: str) -> _JobStatus:
        job = self._document(self._execute(self._command("get", "job", name, "-o", "json")))
        if self._parse_launch(json.dumps(job), name) != native:
            return _UNKNOWN
        status = job.get("status", {})
        if not isinstance(status, dict):
            return _UNKNOWN
        condition_rows = status.get("conditions", [])
        if not isinstance(condition_rows, list) or not all(isinstance(item, dict) for item in condition_rows):
            return _UNKNOWN
        conditions = {item.get("type") for item in condition_rows
                      if item.get("status") == "True" and isinstance(item.get("type"), str)}
        ending = conditions.intersection({"Complete", "Failed", "Suspended"})
        if ending:
            if status.get("active") or status.get("terminating"):
                return _RUNNING
        if ending or status.get("active"):
            _, uid = native.split("/", 1)
            pods = self._document(self._execute(self._command(
                "get", "pods", f"--selector=batch.kubernetes.io/controller-uid={uid}", "-o", "json",
            )))
            if not isinstance(pods.get("items"), list):
                return _UNKNOWN
            phases = []
            for pod in pods["items"]:
                if not isinstance(pod, dict) or not isinstance(pod.get("status", {}), dict):
                    return _UNKNOWN
                phase = pod.get("status", {}).get("phase")
                if not isinstance(phase, str):
                    return _UNKNOWN
                phases.append(phase)
            if not ending:
                return _RUNNING if any(phase != "Pending" for phase in phases) else _STARTING
            if any(phase not in {"Succeeded", "Failed"} for phase in phases):
                return _RUNNING
            if "Complete" in conditions:
                return _JobStatus(StageState.SUCCEEDED, 0)
            if "Failed" in conditions:
                return _JobStatus(StageState.FAILED)
            return _JobStatus(StageState.CANCELLED)
        return _STARTING

    def _render_cancel(self, native: str) -> SchedulerCommand:
        name, uid = native.split("/", 1)
        patch = [{"op": "test", "path": "/metadata/uid", "value": uid},
                 {"op": "add", "path": "/spec/suspend", "value": True}]
        return self._command("patch", "job", name, "--type=json", "--patch=" + canonical_json(patch).decode())


class RayComputeBackend(_SchedulerBackend):
    name = "ray"
    vendors = (AcceleratorVendor.CPU, AcceleratorVendor.NVIDIA_GPU)

    def __init__(
        self, state_dir: str | Path, *, address: str, executor: CommandExecutor | None = None,
        allocator: GangResourceAllocator | None = None, store_incarnation: Callable[[], str] | None = None,
    ) -> None:
        if not address:
            raise ValueError("Ray requires an explicit Jobs server address")
        self.address = address
        super().__init__(state_dir, (address,), executor=executor, allocator=allocator,
                         store_incarnation=store_incarnation)

    def _command(self, verb: str, *argv: str) -> SchedulerCommand:
        return SchedulerCommand(("ray", "job", verb, f"--address={self.address}", *argv))

    def render_launch(self, grant: ExecutionGrant) -> SchedulerCommand:
        _check_grant(grant)
        stage, request = grant.stage, grant.stage.resources
        needs = _requirements(request)
        if (len(needs.groups) > 1 or request.exclusive or needs.vendor not in (None, *self.vendors)
                or request.accelerator_model or request.accelerator_memory_mib or request.slurm_partition):
            raise _unsupported("The Ray reference backend requires a single CPU or generic GPU placement")
        argv = ["--no-wait", f"--submission-id={self._job_name(content_digest(grant))}",
                f"--working-dir={stage.cwd}", f"--entrypoint-num-cpus={request.cpu_cores}"]
        if needs.count:
            argv.append(f"--entrypoint-num-gpus={needs.count}")
        if request.ram_mib:
            argv.append(f"--entrypoint-memory={request.ram_mib * 2**20}")
        prefix = () if stage.timeout_s is None else ("timeout", "--kill-after=5s", f"{stage.timeout_s}s")
        return self._command("submit", *argv, "--", *prefix, *stage.argv)

    def _parse_launch(self, stdout: str, name: str) -> str:
        # The submitted ID is specified by the caller and accepted by a successful CLI call.
        return name

    def _find(self, name: str) -> str | None:
        return name if self._poll(name, name) != _UNKNOWN else None

    def _poll(self, native: str, name: str) -> _JobStatus:
        if native != name:
            return _UNKNOWN
        stdout = self._execute(self._command("status", native))
        tagged = re.escape(f"Job '{native}'")
        states = {
            "succeeded": _JobStatus(StageState.SUCCEEDED, 0), "failed": _JobStatus(StageState.FAILED),
            "was stopped": _JobStatus(StageState.CANCELLED),
        }
        terminal = re.search(rf"{tagged} (succeeded|failed|was stopped)\s*$", stdout, re.MULTILINE)
        if terminal:
            return states[terminal[1]]
        active = re.search(rf"Status for job '{re.escape(native)}': (?:JobStatus\.)?(PENDING|RUNNING)\s*$",
                           stdout, re.MULTILINE)
        if active:
            return _STARTING if active[1] == "PENDING" else _RUNNING
        return _UNKNOWN

    def _render_cancel(self, native: str) -> SchedulerCommand:
        return self._command("stop", "--no-wait", native)


class SSHComputeBackend:
    """Run the local POSIX backend through a preconfigured SSH host and Python environment."""

    def __init__(
        self, host: str, *, state_dir: str = ".looplab/compute", remote_python: str = "python3",
        executor: CommandExecutor | None = None, allocator: GangResourceAllocator | None = None,
        store_incarnation: Callable[[], str] | None = None,
    ) -> None:
        if not host or host.startswith("-") or any(char.isspace() for char in host):
            raise ValueError("SSH requires a valid destination")
        self.host = host
        self.state_dir = state_dir
        self.remote_python = remote_python
        self._executor = executor if executor is not None else SubprocessExecutor()
        self._allocator = allocator
        self._store_incarnation = store_incarnation
        self._runner_id = "ssh:" + content_digest((host, state_dir))

    def capabilities(self) -> ComputeCapabilities:
        return ComputeCapabilities(("ssh",), (AcceleratorVendor.CPU,),
                                   ("render_launch", "durable_remote_custody", "process_session", "cancel"))

    def _fence(self, invocation: str, fence: ExecutionFence) -> None:
        if self._store_incarnation is not None and fence.store_incarnation_id != self._store_incarnation():
            raise _unknown("The execution fence belongs to a prior store incarnation")
        if self._allocator is not None:
            self._allocator.validate_fence(invocation, fence)

    def _render(self, method: str, payload: object) -> SchedulerCommand:
        entrypoint = "from looplab_v2.adapters.compute.local_process import _ssh_worker; _ssh_worker()"
        remote = shlex.join((self.remote_python, "-c", entrypoint))
        return SchedulerCommand(("ssh", "-o", "BatchMode=yes", self.host, remote),
                                canonical_json({"method": method, "state_dir": self.state_dir,
                                                "payload": payload}).decode())

    def render_launch(self, grant: ExecutionGrant) -> SchedulerCommand:
        _check_grant(grant)
        request = grant.stage.resources
        if _requirements(request).count or request.exclusive or request.slurm_partition:
            raise _unsupported("The SSH reference backend supports CPU stages on a preconfigured host")
        return self._render("launch", grant)

    def _call(self, command: SchedulerCommand) -> dict:
        try:
            result = self._executor(command)
            if not result.returncode:
                reply = json.loads(result.stdout)
                if isinstance(reply, dict):
                    return reply
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise _unknown("SSH worker response could not be confirmed") from exc
        raise _unknown("SSH worker did not return a confirmed result")

    def launch(self, grant: ExecutionGrant) -> LaunchReceipt:
        command = self.render_launch(grant)
        self._fence(grant.invocation_key, grant.fence)
        if self._allocator is not None:
            self._allocator.bind_execution(grant.reservation, grant.invocation_key, grant.fence,
                                           grant.stage.resources, runner_id=self._runner_id)
        self._fence(grant.invocation_key, grant.fence)
        try:
            row = self._call(command)
            ref = ExecutionRef(**row["ref"])
            fence = ExecutionFence(**row["fence"])
            state = StageState(row["state"])
        except (KeyError, TypeError, ValueError) as exc:
            raise _unknown("SSH worker did not return valid launch custody") from exc
        if ref.invocation_key != grant.invocation_key or fence != grant.fence or not ref.native_id or not ref.boot_id:
            raise _unknown("SSH worker returned a mismatched launch identity")
        return LaunchReceipt(ref, fence, state)

    def reconcile(self, lookup: ExecutionLookup) -> ExecutionObservation:
        self._fence(lookup.invocation_key, lookup.fence)
        observation = self._observe(lookup)
        if self._allocator is not None:
            self._allocator.mark_unknown(None, lookup.invocation_key, lookup.fence,
                                         observation.state == StageState.UNKNOWN)
        return observation

    def _observe(self, lookup: ExecutionLookup) -> ExecutionObservation:
        try:
            row = self._call(self._render("reconcile", lookup))
            ref = ExecutionRef(**row["ref"]) if row.get("ref") else None
            fence = ExecutionFence(**row["fence"])
            state = StageState(row["state"])
            raw_proof = row.get("release_proof")
            proof = None
            if raw_proof is not None:
                proof = ReleaseProof(**{**raw_proof, "fence": ExecutionFence(**raw_proof["fence"])})
            if row["invocation_key"] != lookup.invocation_key or fence != lookup.fence or (
                ref is not None and ref.invocation_key != lookup.invocation_key
            ) or lookup.native_ref is not None and ref not in (None, lookup.native_ref):
                raise _unknown("SSH worker returned a mismatched execution identity")
            if state in _TERMINAL and (proof is None or proof.invocation_key != lookup.invocation_key
                                      or proof.fence != fence or not proof.evidence_ref
                                      or proof.never_spawned == proof.tree_terminated):
                raise _unknown("SSH worker did not prove physical termination")
            if state == StageState.RUNNING and (ref is None or not ref.native_id or not ref.boot_id):
                raise _unknown("SSH worker did not identify a running process")
            if state == StageState.SUCCEEDED and (type(row.get("exit_code")) is not int or row["exit_code"] != 0
                                                  or ref is None or proof.never_spawned):
                raise _unknown("SSH worker did not confirm a successful exit")
            return ExecutionObservation(lookup.invocation_key, fence, state, ref, row.get("exit_code"),
                                        row.get("output_manifest_ref"), proof)
        except ProtocolError as exc:
            if exc.code != ErrorCode.EXECUTION_UNKNOWN:
                raise
        except (KeyError, TypeError, ValueError):
            return ExecutionObservation(lookup.invocation_key, lookup.fence, StageState.UNKNOWN, lookup.native_ref)
        return ExecutionObservation(lookup.invocation_key, lookup.fence, StageState.UNKNOWN, lookup.native_ref)

    def cancel(self, target: ExecutionRef, fence: ExecutionFence) -> CancelReceipt:
        self._fence(target.invocation_key, fence)
        try:
            receipt = CancelReceipt(**self._call(self._render("cancel", {"target": target, "fence": fence})))
            if not receipt.requested or receipt.checkpoint != "not_collected" or (
                receipt.termination_confirmed and not receipt.evidence_ref
            ):
                return CancelReceipt(True)
            return receipt
        except ProtocolError as exc:
            if exc.code != ErrorCode.EXECUTION_UNKNOWN:
                raise
        except (TypeError, ValueError):
            return CancelReceipt(True)
        return CancelReceipt(True)
