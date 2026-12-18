"""Reference adapters for native schedulers and the remote POSIX runner."""

from __future__ import annotations

from abc import ABC, abstractmethod
from base64 import urlsafe_b64encode
import json
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from math import ceil, isfinite
from pathlib import Path
from typing import NotRequired, Protocol, TypedDict, TypeVar

from looplab.protocol.dto import (
    CancelReceipt, ComputeCapabilities, ExecutionFence, ExecutionGrant, ExecutionLookup,
    ExecutionObservation, ExecutionRef, LaunchReceipt, ReleaseProof, ReservationRef,
    ResourceSpec, StageState, canonical_json, content_digest,
)
from looplab.protocol.errors import ErrorCode, ProtocolError

from .accelerators import AcceleratorVendor, normalize_vendor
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
    never_spawned: bool = False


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

    def _request_cancel(self, native: str) -> None:
        self._execute(self._render_cancel(native))

    def _leased_vendor(
        self, grant: ExecutionGrant, requested: AcceleratorVendor | None, count: int,
    ) -> AcceleratorVendor | None:
        if grant.stage.resources.gpu_indices:
            raise _unsupported("A remote scheduler cannot enforce local physical GPU indices")
        if self._allocator is None or not count:
            return requested
        devices = self._allocator.leased_devices(grant.reservation)
        vendors = {normalize_vendor(str(row["vendor"])) for row in devices}
        if len(devices) != count or len(vendors) != 1 or requested is not None and requested not in vendors:
            raise _unsupported("The scheduler request does not match the reserved accelerators")
        return next(iter(vendors))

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
        record = {**record, "terminal": (state.state, state.exit_code, state.never_spawned)}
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
                self._request_cancel(target.native_id)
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
        tpu_gres: str | None = None, tpu_constraints: Mapping[str, str] | None = None,
    ) -> None:
        self.partition = partition
        self.cluster = cluster
        self.gpu_types = dict(gpu_types or {})
        self.tpu_gres = tpu_gres
        self.tpu_constraints = dict(tpu_constraints or {})
        if tpu_gres:
            if not re.fullmatch(r"[a-zA-Z0-9_]+", tpu_gres):
                raise ValueError("Invalid Slurm TPU GRES name")
            self.vendors += (AcceleratorVendor.GOOGLE_TPU,)
        super().__init__(state_dir, (cluster,), executor=executor, allocator=allocator,
                         store_incarnation=store_incarnation)

    def capabilities(self) -> ComputeCapabilities:
        base = super().capabilities()
        return replace(base, features=(*base.features, "gang"))

    def _command(self, program: str, *argv: str) -> SchedulerCommand:
        cluster = (f"--clusters={self.cluster}",) if self.cluster else ()
        return SchedulerCommand((program, *cluster, *argv))

    def render_launch(self, grant: ExecutionGrant) -> SchedulerCommand:
        _check_grant(grant)
        stage, request = grant.stage, grant.stage.resources
        needs = _requirements(request)
        vendor = self._leased_vendor(grant, needs.vendor, needs.count)
        if vendor not in (None, *self.vendors):
            raise _unsupported("Configure a Slurm GRES before requesting TPUs")
        argv = ["--parsable", "--no-requeue", f"--job-name={self._job_name(content_digest(grant))}",
                f"--chdir={stage.cwd}", f"--cpus-per-task={max(1, request.cpu_cores)}"]
        if partition := request.slurm_partition or self.partition:
            argv.append(f"--partition={partition}")
        if request.ram_mib:
            argv.append(f"--mem={request.ram_mib}M")
        if request.node_exclusive:
            argv.append("--exclusive")
        if stage.timeout_s is not None:
            argv.append(f"--time={ceil(stage.timeout_s / 60)}")
        nodes = len(needs.groups) or 1
        env_assignments = tuple(f"{k}={v}" for k, v in sorted(stage.env.items()))
        step: tuple[str, ...] = ("env", *env_assignments) if env_assignments else ()
        if needs.count:
            gpu_type = self.gpu_types.get(str(vendor), "")
            if vendor == AcceleratorVendor.GOOGLE_TPU and request.tpu_slice:
                constraint = self.tpu_constraints.get(request.tpu_slice)
                if not constraint:
                    raise _unsupported("Configure a Slurm feature for the requested TPU slice")
                argv.append(f"--constraint={constraint}")
            if request.accelerator_memory_mib and not (request.accelerator_model or gpu_type):
                raise _unsupported("Configure a Slurm GRES type matching the requested device memory")
            if vendor == AcceleratorVendor.AMD_ROCM and not (gpu_type or request.accelerator_model):
                raise _unsupported("Configure a Slurm GRES type for ROCm")
            gpu_type = request.accelerator_model or gpu_type
            if gpu_type and not re.fullmatch(r"[a-zA-Z0-9_.-]+", gpu_type):
                raise _unsupported("Slurm requires a valid GRES type")
            if len(set(needs.groups)) > 1:
                raise _unsupported("Slurm reference gangs require equal GPU counts per node")
            per_node = needs.count // nodes
            gres = f"{gpu_type}:{per_node}" if gpu_type else str(per_node)
            resource = f"--gres={self.tpu_gres}:{gres}" if vendor == AcceleratorVendor.GOOGLE_TPU else (
                f"--gpus-per-node={gres}"
            )
            argv.extend((f"--nodes={nodes}", resource))
            if nodes > 1:
                argv.append(f"--ntasks={nodes}")
                step = ("srun", f"--nodes={nodes}", f"--ntasks={nodes}", "--ntasks-per-node=1",
                        "--kill-on-bad-exit=1", resource, "env", *env_assignments, f"LOOPLAB_NODE_COUNT={nodes}",
                        "sh", "-c", 'LOOPLAB_HEAD_HOST=$(scontrol show hostnames "$SLURM_JOB_NODELIST" | head -n 1); '
                        'export LOOPLAB_HEAD_HOST LOOPLAB_NODE_RANK="$SLURM_PROCID"; exec "$@"', "looplab")
            else:
                step = ("env", *env_assignments, "LOOPLAB_NODE_COUNT=1", "LOOPLAB_NODE_RANK=0")
        return self._command("sbatch", *argv, "--wrap=exec " + shlex.join((*step, *stage.argv)))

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
        volcano_queue: str | None = None, tpu_selectors: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        if not image or not namespace or not tpu_resource:
            raise ValueError("Kubernetes requires a namespace, image, and TPU resource name")
        self.image = image
        self.namespace = namespace
        self.context = context
        self.node_selector = dict(node_selector or {})
        self.tpu_resource = tpu_resource
        self.volcano_queue = volcano_queue
        self.tpu_selectors = {key: dict(value) for key, value in (tpu_selectors or {}).items()}
        self._job_resource = "jobs.batch.volcano.sh" if volcano_queue else "job"
        endpoint = (namespace, context, "volcano") if volcano_queue else (namespace, context)
        super().__init__(state_dir, endpoint, executor=executor, allocator=allocator,
                         store_incarnation=store_incarnation)

    def capabilities(self) -> ComputeCapabilities:
        base = super().capabilities()
        return replace(base, features=(*base.features, "gang")) if self.volcano_queue else base

    def _command(self, *argv: str, stdin: str | None = None) -> SchedulerCommand:
        context = (f"--context={self.context}",) if self.context else ()
        return SchedulerCommand(("kubectl", f"--namespace={self.namespace}", *context, *argv), stdin)

    def render_launch(self, grant: ExecutionGrant) -> SchedulerCommand:
        _check_grant(grant)
        stage, request = grant.stage, grant.stage.resources
        needs = _requirements(request)
        if request.node_exclusive or request.slurm_partition:
            raise _unsupported("Kubernetes placement cannot enforce node exclusivity or Slurm partitions")
        nodes = len(needs.groups) or 1
        if nodes > 1 and not self.volcano_queue:
            raise _unsupported("Configure a Volcano queue for atomic Kubernetes gangs")
        selector = dict(self.node_selector)
        if request.tpu_slice:
            selected = self.tpu_selectors.get(request.tpu_slice)
            if not selected or any(key in selector and selector[key] != value for key, value in selected.items()):
                raise _unsupported("Configure a Kubernetes selector for the requested TPU slice")
            selector.update(selected)
        if (request.accelerator_model or request.accelerator_memory_mib) and not selector:
            raise _unsupported("Configure a Kubernetes node selector for the requested accelerator hardware")
        resources: dict[str, str] = {}
        if request.cpu_cores > 0:
            resources["cpu"] = str(request.cpu_cores)
        if request.ram_mib:
            resources["memory"] = f"{request.ram_mib}Mi"
        if needs.count:
            vendor = self._leased_vendor(grant, needs.vendor, needs.count) or AcceleratorVendor.NVIDIA_GPU
            resource_keys = {AcceleratorVendor.NVIDIA_GPU: "nvidia.com/gpu",
                             AcceleratorVendor.AMD_ROCM: "amd.com/gpu",
                             AcceleratorVendor.GOOGLE_TPU: self.tpu_resource}
            resource_key = resource_keys[vendor]
            resources[resource_key] = str(needs.count)
        name = self._job_name(content_digest(grant))
        container_env = [{"name": k, "value": v} for k, v in sorted(stage.env.items())]
        container: dict[str, object] = {
            "name": "stage", "image": self.image, "command": list(stage.argv),
            "resources": {"requests": resources, "limits": resources},
        }
        if container_env:
            container["env"] = container_env
        if stage.cwd != ".":
            container["workingDir"] = stage.cwd
        pod_spec = {"restartPolicy": "Never", "nodeSelector": selector, "containers": [container]}
        template = {"spec": pod_spec}
        spec = {"backoffLimit": 0, "template": template}
        if stage.timeout_s is not None:
            spec["activeDeadlineSeconds"] = ceil(stage.timeout_s)
        manifest = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name}, "spec": spec}
        if self.volcano_queue:
            pod_label = {"looplab-job": name}
            container["env"] = [
                *container_env,
                {"name": "LOOPLAB_NODE_COUNT", "value": str(nodes)},
                {"name": "LOOPLAB_HEAD_HOST", "value": f"{name}-rank-0-0.{name}"},
            ]
            pod_spec["affinity"] = {"podAntiAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [
                {"topologyKey": "kubernetes.io/hostname", "labelSelector": {"matchLabels": pod_label}}
            ]}}
            pod_spec["schedulerName"] = "volcano"
            if stage.timeout_s is not None:
                pod_spec["activeDeadlineSeconds"] = ceil(stage.timeout_s)
            tasks = []
            for index, count in enumerate(needs.groups or (needs.count,)):
                rank_resources = {**resources, resource_key: str(count)} if count else resources
                rank_container = {**container, "resources": {"requests": rank_resources, "limits": rank_resources},
                                  "env": [*container["env"], {"name": "LOOPLAB_NODE_RANK", "value": str(index)}]}
                tasks.append({"name": f"rank-{index}", "replicas": 1,
                              "template": {"metadata": {"labels": pod_label},
                                           "spec": {**pod_spec, "containers": [rank_container]}}})
            manifest["apiVersion"] = "batch.volcano.sh/v1alpha1"
            manifest["spec"] = {"minAvailable": nodes, "schedulerName": "volcano", "queue": self.volcano_queue,
                                "maxRetry": 1, "plugins": {"svc": ["--publish-not-ready-addresses=true"]},
                                "tasks": tasks,
                                "policies": [{"event": "PodFailed", "action": "TerminateJob"}]}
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
        output = self._execute(self._command("get", self._job_resource, name, "--ignore-not-found", "-o", "json"))
        return self._parse_launch(output, name) if output.strip() else None

    def _poll(self, native: str, name: str) -> _JobStatus:
        job = self._document(self._execute(self._command("get", self._job_resource, name, "-o", "json")))
        if self._parse_launch(json.dumps(job), name) != native:
            return _UNKNOWN
        status = job.get("status", {})
        if not isinstance(status, dict):
            return _UNKNOWN
        if self.volcano_queue:
            return self._poll_volcano(status, name, native.split("/", 1)[1])
        condition_rows = status.get("conditions", [])
        if not isinstance(condition_rows, list) or not all(isinstance(item, dict) for item in condition_rows):
            return _UNKNOWN
        conditions = {item.get("type") for item in condition_rows
                      if item.get("status") == "True" and isinstance(item.get("type"), str)}
        ending = conditions.intersection({"Complete", "Failed", "Suspended"})
        if ending and (status.get("active") or status.get("terminating")):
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

    def _poll_volcano(self, status: dict, name: str, uid: str) -> _JobStatus:
        state = status.get("state", {})
        phase = state.get("phase") if isinstance(state, dict) else None
        if phase in (None, "Pending"):
            return _STARTING
        if phase in ("Running", "Aborting", "Terminating", "Completing", "Restarting"):
            return _RUNNING
        terminal = {"Completed": _JobStatus(StageState.SUCCEEDED, 0),
                    "Aborted": _JobStatus(StageState.CANCELLED),
                    "Terminated": _JobStatus(StageState.FAILED), "Failed": _JobStatus(StageState.FAILED)}
        if not isinstance(phase, str) or phase not in terminal:
            return _UNKNOWN
        pods = self._document(self._execute(self._command("get", "pods", f"--selector=looplab-job={name}",
                                                          "-o", "json"))).get("items")
        if not isinstance(pods, list):
            return _UNKNOWN
        for pod in pods:
            if not isinstance(pod, dict) or not isinstance(pod.get("status"), dict) or (
                not isinstance(pod.get("metadata"), dict)
            ):
                return _UNKNOWN
            owners = pod["metadata"].get("ownerReferences", [])
            if not isinstance(owners, list) or not all(isinstance(owner, dict) for owner in owners):
                return _UNKNOWN
            if any(owner.get("uid") == uid for owner in owners) and pod["status"].get("phase") not in (
                "Succeeded", "Failed"
            ):
                return _RUNNING
        return terminal[phase]

    def _render_cancel(self, native: str) -> SchedulerCommand:
        name, uid = native.split("/", 1)
        if self.volcano_queue:
            manifest = {
                "apiVersion": "bus.volcano.sh/v1alpha1", "kind": "Command",
                "metadata": {"generateName": f"{name}-abort-"},
                "action": "AbortJob", "target": {"apiVersion": "batch.volcano.sh/v1alpha1",
                                                "kind": "Job", "name": name, "uid": uid},
            }
            return self._command("create", "-f", "-", stdin=canonical_json(manifest).decode())
        patch = [{"op": "test", "path": "/metadata/uid", "value": uid},
                 {"op": "add", "path": "/spec/suspend", "value": True}]
        return self._command("patch", "job", name, "--type=json", "--patch=" + canonical_json(patch).decode())


class RayComputeBackend(_SchedulerBackend):
    """Run gangs with Ray placement groups and a shared, trusted runner state directory."""

    name = "ray"
    vendors = (AcceleratorVendor.CPU, AcceleratorVendor.NVIDIA_GPU)

    def __init__(
        self, state_dir: str | Path, *, address: str, executor: CommandExecutor | None = None,
        allocator: GangResourceAllocator | None = None, store_incarnation: Callable[[], str] | None = None,
        gang_state_dir: str | Path | None = None, hardware_resources: Mapping[str, str] | None = None,
    ) -> None:
        if not address:
            raise ValueError("Ray requires an explicit Jobs server address")
        self.address = address
        self.gang_state_dir = Path(gang_state_dir).resolve() if gang_state_dir is not None else None
        self.hardware_resources = dict(hardware_resources or {})
        if self.gang_state_dir is not None:
            self.gang_state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            self.vendors = tuple(AcceleratorVendor)
        endpoint = (address, str(self.gang_state_dir)) if self.gang_state_dir is not None else (address,)
        super().__init__(state_dir, endpoint, executor=executor, allocator=allocator,
                         store_incarnation=store_incarnation)

    def capabilities(self) -> ComputeCapabilities:
        base = super().capabilities()
        return replace(base, features=(*base.features, "gang")) if self.gang_state_dir is not None else base

    def _command(self, verb: str, *argv: str) -> SchedulerCommand:
        return SchedulerCommand(("ray", "job", verb, f"--address={self.address}", *argv))

    def render_launch(self, grant: ExecutionGrant) -> SchedulerCommand:
        _check_grant(grant)
        stage, request = grant.stage, grant.stage.resources
        needs = _requirements(request)
        if self.gang_state_dir is not None:
            return self._render_gang(grant)
        vendor = self._leased_vendor(grant, needs.vendor, needs.count)
        if (len(needs.groups) > 1 or request.node_exclusive or vendor not in (None, *self.vendors)
                or request.accelerator_model or request.accelerator_memory_mib or request.slurm_partition):
            raise _unsupported("The Ray reference backend requires a single CPU or generic GPU placement")
        argv = ["--no-wait", f"--submission-id={self._job_name(content_digest(grant))}",
                f"--working-dir={stage.cwd}", f"--entrypoint-num-cpus={request.cpu_cores}"]
        if needs.count:
            argv.append(f"--entrypoint-num-gpus={needs.count}")
        if request.ram_mib:
            argv.append(f"--entrypoint-memory={request.ram_mib * 2**20}")
        if stage.env:
            argv.append(f"--runtime-env-json={canonical_json({'env_vars': dict(stage.env)}).decode()}")
        prefix = () if stage.timeout_s is None else ("timeout", "--kill-after=5s", f"{stage.timeout_s}s")
        return self._command("submit", *argv, "--", *prefix, *stage.argv)

    def _render_gang(self, grant: ExecutionGrant) -> SchedulerCommand:
        stage, request = grant.stage, grant.stage.resources
        needs = _requirements(request)
        if request.node_exclusive or request.slurm_partition:
            raise _unsupported("Ray bundles do not guarantee node exclusivity or Slurm partitions")
        vendor = self._leased_vendor(grant, needs.vendor, needs.count) or AcceleratorVendor.NVIDIA_GPU
        # Ray's GPU resource is shared by NVIDIA and ROCm. A site resource identifies ROCm
        # nodes, hardware memory classes, and a particular provisioned TPU slice.
        labels = []
        if vendor == AcceleratorVendor.AMD_ROCM:
            labels.append(vendor)
        if request.accelerator_model or request.accelerator_memory_mib:
            labels.append(request.accelerator_model or str(vendor))
        if request.tpu_slice:
            labels.append(request.tpu_slice)
        if any(not self.hardware_resources.get(label) for label in labels):
            raise _unsupported("Configure Ray custom resources for the requested hardware or TPU slice")
        common = {self.hardware_resources[label]: 0.001 for label in labels}
        if {"CPU", "GPU", "TPU", "memory"}.intersection(common):
            raise _unsupported("Ray hardware selectors must use custom resources")
        if request.cpu_cores:
            common["CPU"] = request.cpu_cores
        if request.ram_mib:
            common["memory"] = request.ram_mib * 2**20
        device_key = "TPU" if vendor == AcceleratorVendor.GOOGLE_TPU else "GPU"
        bundles = [{**common, **({device_key: count} if count else {})} for count in needs.groups or (needs.count,)]
        if any(not bundle for bundle in bundles):
            raise _unsupported("Ray needs at least one schedulable resource per bundle")
        name = self._job_name(content_digest(grant))
        payload = urlsafe_b64encode(canonical_json({
            "argv": stage.argv, **({"env": dict(stage.env)} if stage.env else {}),
            "timeout_s": stage.timeout_s, "vendor": vendor,
            "bundles": bundles, "strategy": "STRICT_SPREAD" if len(bundles) > 1 else "STRICT_PACK",
            "directory": str(self.gang_state_dir / name), "name": name,
        })).decode()
        extra_args = (
            (f"--runtime-env-json={canonical_json({'env_vars': dict(stage.env)}).decode()}",)
            if stage.env else ()
        )
        return self._command("submit", "--no-wait", f"--submission-id={name}", f"--working-dir={stage.cwd}",
                             *extra_args, "--", "python", "-m", "looplab.adapters.compute.ray_gang", payload)

    def _parse_launch(self, stdout: str, name: str) -> str:
        # The submitted ID is specified by the caller and accepted by a successful CLI call.
        return name

    def _find(self, name: str) -> str | None:
        return name if self._poll(name, name) != _UNKNOWN else None

    def _poll(self, native: str, name: str) -> _JobStatus:
        if native != name:
            return _UNKNOWN
        if self.gang_state_dir is not None:
            try:
                record = _read(self.gang_state_dir / name / "terminal.json")
            except (OSError, ValueError):
                return _UNKNOWN
            if record is not None:
                try:
                    state = StageState(record["state"])
                    code, absent = record["exit_code"], record["never_spawned"]
                    if record["name"] == name and state in _TERMINAL and type(absent) is bool and (
                        code is None or type(code) is int
                    ) and (state != StageState.SUCCEEDED or code == 0 and not absent):
                        return _JobStatus(state, code, absent)
                except (KeyError, ValueError, TypeError):
                    return _UNKNOWN
                return _UNKNOWN
        stdout = self._execute(self._command("status", native))
        tagged = re.escape(f"Job '{native}'")
        states = {
            "succeeded": _JobStatus(StageState.SUCCEEDED, 0), "failed": _JobStatus(StageState.FAILED),
            "was stopped": _JobStatus(StageState.CANCELLED),
        }
        terminal = re.search(rf"{tagged} (succeeded|failed|was stopped)\s*$", stdout, re.MULTILINE)
        if terminal:
            return _UNKNOWN if self.gang_state_dir is not None else states[terminal[1]]
        active = re.search(rf"Status for job '{re.escape(native)}': (?:JobStatus\.)?(PENDING|RUNNING)\s*$",
                           stdout, re.MULTILINE)
        if active:
            if active[1] == "PENDING" or self.gang_state_dir is not None and not (
                self.gang_state_dir / name / "running.json"
            ).exists():
                return _STARTING
            return _RUNNING
        return _UNKNOWN

    def _render_cancel(self, native: str) -> SchedulerCommand:
        return self._command("stop", "--no-wait", native)

    def _request_cancel(self, native: str) -> None:
        if self.gang_state_dir is None:
            super()._request_cancel(native)
            return
        # Killing the Ray driver can lose evidence for subprocesses on other nodes.
        directory = self.gang_state_dir / native
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            _write(directory / "cancel.json", {"name": native})
        except OSError as exc:
            raise _unknown("Ray gang cancellation could not reach runner custody") from exc


class _SSHNode:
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

    def _render(self, method: str, payload: object, **options: object) -> SchedulerCommand:
        entrypoint = "from looplab.adapters.compute.local_process import _ssh_worker; _ssh_worker()"
        remote = shlex.join((self.remote_python, "-c", entrypoint))
        return SchedulerCommand(("ssh", "-o", "BatchMode=yes", self.host, remote),
                                canonical_json({"method": method, "state_dir": self.state_dir,
                                                "payload": payload, **options}).decode())

    def render_launch(self, grant: ExecutionGrant) -> SchedulerCommand:
        _check_grant(grant)
        request = grant.stage.resources
        if _requirements(request).count or request.node_exclusive or request.slurm_partition:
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
        return self._launch_reply(command, grant.invocation_key, grant.fence)

    def _launch_reply(self, command: SchedulerCommand, invocation: str, expected: ExecutionFence) -> LaunchReceipt:
        try:
            row = self._call(command)
            ref = ExecutionRef(**row["ref"])
            fence = ExecutionFence(**row["fence"])
            state = StageState(row["state"])
        except (KeyError, TypeError, ValueError) as exc:
            raise _unknown("SSH worker did not return valid launch custody") from exc
        if (ref.invocation_key != invocation or fence != expected or not ref.native_id
                or not ref.boot_id or state not in (StageState.STARTING, StageState.RUNNING)):
            raise _unknown("SSH worker returned a mismatched launch identity")
        return LaunchReceipt(ref, fence, state)

    def reconcile(self, lookup: ExecutionLookup) -> ExecutionObservation:
        self._fence(lookup.invocation_key, lookup.fence)
        observation = self._observe(lookup)
        if self._allocator is not None:
            self._allocator.mark_unknown(None, lookup.invocation_key, lookup.fence,
                                         observation.state == StageState.UNKNOWN)
        return observation

    def _observe(self, lookup: ExecutionLookup, *, method: str = "reconcile") -> ExecutionObservation:
        try:
            row = self._call(self._render(method, lookup))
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
                                      or type(proof.tree_terminated) is not bool
                                      or type(proof.never_spawned) is not bool
                                      or proof.never_spawned == proof.tree_terminated):
                raise _unknown("SSH worker did not prove physical termination")
            if state not in _TERMINAL and proof is not None:
                raise _unknown("SSH worker reported termination while an execution may be live")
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


class _SSHRank(TypedDict):
    node: str
    key: str
    argv: tuple[str, ...]
    stdin: str | None
    ref: NotRequired[ExecutionRef | dict[str, str] | None]


_RankResult = TypeVar("_RankResult")


class SSHComputeBackend(_SSHNode):
    """Run on one SSH host or fan a leased gang out to configured inventory hosts.

    Gang mode keeps a separate coordinator journal. Each remote host runs the
    same LoopLab installation and retains its own process-tree custody.
    """

    def __init__(
        self, host: str, *, state_dir: str = ".looplab/compute", remote_python: str = "python3",
        executor: CommandExecutor | None = None, allocator: GangResourceAllocator | None = None,
        store_incarnation: Callable[[], str] | None = None,
        hosts: Mapping[str, str] | None = None, coordinator_state_dir: str | Path | None = None,
    ) -> None:
        super().__init__(host, state_dir=state_dir, remote_python=remote_python, executor=executor,
                         allocator=allocator, store_incarnation=store_incarnation)
        if hosts is not None and coordinator_state_dir is None:
            raise ValueError("SSH gangs require a durable coordinator state directory")
        destinations = {"local": host, **(hosts or {})}
        self._nodes = {node: _SSHNode(destination, state_dir=state_dir, remote_python=remote_python,
                                     executor=self._executor) for node, destination in destinations.items()}
        self._gang_custody = None
        if coordinator_state_dir is not None:
            self._endpoint = "ssh-gang:" + content_digest((state_dir, destinations))
            self._gang_custody = _Custody(Path(coordinator_state_dir) / self._endpoint.replace(":", "-"))
            self._runner_id = self._endpoint + ":" + content_digest(str(self._gang_custody.path))
            if self._allocator is not None and hasattr(self._allocator, "configure_backend_capabilities"):
                self._allocator.configure_backend_capabilities(self.capabilities())

    def capabilities(self) -> ComputeCapabilities:
        base = super().capabilities()
        if self._gang_custody is None:
            return base
        vendors = tuple(AcceleratorVendor) if self._allocator is not None else base.accelerator_vendors
        return replace(base, accelerator_vendors=vendors, features=(*base.features, "gang", "distinct_host_groups"))

    def _ranks(self, grant: ExecutionGrant) -> list[_SSHRank]:
        _check_grant(grant)
        stage, request = grant.stage, grant.stage.resources
        needs = _requirements(request)
        if self._allocator is None and (needs.count or request.node_exclusive or request.slurm_partition):
            raise _unsupported("SSH accelerator gangs need a configured allocator")
        resources = self._allocator.leased_resources(grant.reservation) if self._allocator is not None else ()
        devices = {}
        for row in resources:
            if row["kind"] == "accelerator":
                devices.setdefault(row["node"], []).append({**row, "node": "local"})
        anchor = next((row["node"] for row in resources if row["kind"] in {"cpu", "ram"}), "local")
        if not devices:
            devices[anchor] = []
        if sorted(map(len, devices.values())) != sorted(needs.groups or (needs.count,)) or (
            any(node not in self._nodes for node in devices)
        ):
            raise _unsupported("The SSH inventory cannot map each gang group to a configured host")
        nodes = sorted(devices)
        destinations = [self._nodes[node].host.rsplit("@", 1)[-1] for node in nodes]
        if len(set(destinations)) != len(nodes):
            raise _unsupported("SSH gang groups require distinct hosts")
        ranks: list[_SSHRank] = []
        for rank, node in enumerate(nodes):
            assigned = devices[node]
            local = replace(stage, resources=replace(request, accelerator_count=len(assigned),
                                                     topology=None, gang=False))
            key = "ssh-rank:" + content_digest((grant.invocation_key, node))
            member = replace(grant, invocation_key=key, stage=local, request_digest=content_digest(local))
            environment = {"LOOPLAB_NODE_COUNT": str(len(nodes)), "LOOPLAB_NODE_RANK": str(rank),
                           "LOOPLAB_HEAD_HOST": destinations[0]}
            command = self._nodes[node]._render("launch", member, assigned_devices=assigned,
                                                rank_environment=environment)
            ranks.append({"node": node, "key": key, "argv": command.argv, "stdin": command.stdin})
        return ranks

    def render_gang_launch(self, grant: ExecutionGrant) -> tuple[SchedulerCommand, ...]:
        """Render one authenticated command per physical execution host."""
        if self._gang_custody is None:
            return (super().render_launch(grant),)
        return tuple(SchedulerCommand(rank["argv"], rank["stdin"]) for rank in self._ranks(grant))

    def render_launch(self, grant: ExecutionGrant) -> SchedulerCommand:
        commands = self.render_gang_launch(grant)
        if len(commands) != 1:
            raise _unsupported("Use render_gang_launch to inspect all SSH launch commands")
        return commands[0]

    def _gang_ref(self, invocation: str, record: dict) -> ExecutionRef:
        return ExecutionRef(invocation, record["digest"], self._endpoint)

    @staticmethod
    def _parallel(function: Callable[[_SSHRank], _RankResult], ranks: list[_SSHRank]) -> list[_RankResult]:
        with ThreadPoolExecutor(max_workers=min(16, len(ranks))) as executor:
            return list(executor.map(function, ranks))

    def launch(self, grant: ExecutionGrant) -> LaunchReceipt:
        if self._gang_custody is None:
            return super().launch(grant)
        _check_grant(grant)
        self._fence(grant.invocation_key, grant.fence)
        with self._gang_custody.locked(grant.invocation_key) as path:
            record = _read(path)
            digest = content_digest(grant)
            if record and record["digest"] != digest:
                raise _unknown("SSH gang launch does not hold this execution identity")
            if record is None:
                record = {"digest": digest, "fence": grant.fence, "ranks": self._ranks(grant)}
                if self._allocator is not None:
                    self._allocator.bind_execution(grant.reservation, grant.invocation_key, grant.fence,
                                                   grant.stage.resources, runner_id=self._runner_id)
                _write(path, record)
            self._fence(grant.invocation_key, grant.fence)
            if not all(rank.get("ref") for rank in record["ranks"]):
                if record.get("stopping"):
                    raise _unknown("SSH gang stopped before every rank acquired custody")

                def launch_rank(rank: _SSHRank) -> ExecutionRef | dict[str, str] | None:
                    if (ref := rank.get("ref")) is not None:
                        return ref
                    command = SchedulerCommand(tuple(rank["argv"]), rank["stdin"])
                    try:
                        return self._nodes[rank["node"]]._launch_reply(command, rank["key"], grant.fence).ref
                    except ProtocolError as exc:
                        if exc.code != ErrorCode.EXECUTION_UNKNOWN:
                            raise
                        return None

                refs = self._parallel(launch_rank, record["ranks"])
                for rank, ref in zip(record["ranks"], refs, strict=True):
                    rank["ref"] = ref
                _write(path, record)
                if any(ref is None for ref in refs):
                    raise _unknown("SSH gang launch replies are incomplete")
            return LaunchReceipt(self._gang_ref(grant.invocation_key, record), grant.fence)

    def _gang_observation(self, lookup: ExecutionLookup, *, cancel: bool = False) -> ExecutionObservation:
        key, fence = lookup.invocation_key, lookup.fence
        self._fence(key, fence)
        if self._gang_custody is None:
            raise _unknown("SSH gang custody is unavailable")
        with self._gang_custody.locked(key) as path:
            record = _read(path)
            if record is None:
                return ExecutionObservation(key, fence, StageState.UNKNOWN)
            ref = self._gang_ref(key, record)
            if ExecutionFence(**record["fence"]) != fence or lookup.native_ref not in (None, ref):
                raise _unknown("SSH gang lookup does not hold this execution identity and fence")
            if "terminal" not in record:
                # Persist the decision before sending any remote stops so reconciliation
                # continues to drain the gang after a lost reply or coordinator restart.
                if cancel and not record.get("stopping"):
                    record["stopping"] = True
                    _write(path, record)

                method = "stop" if record.get("stopping") else "reconcile"

                def observe_rank(rank: _SSHRank) -> ExecutionObservation:
                    ref = rank.get("ref")
                    native = ExecutionRef(**ref) if isinstance(ref, dict) else ref
                    return self._nodes[rank["node"]]._observe(ExecutionLookup(rank["key"], fence, native),
                                                              method=method)

                observations = self._parallel(observe_rank, record["ranks"])
                for rank, observation in zip(record["ranks"], observations, strict=True):
                    if observation.ref is not None:
                        rank["ref"] = observation.ref
                if all(row.release_proof for row in observations):
                    states = {row.state for row in observations}
                    state = next((candidate for candidate in (StageState.FAILED, StageState.CRASHED,
                                                              StageState.CANCELLED) if candidate in states),
                                 StageState.SUCCEEDED)
                    code = 0 if state == StageState.SUCCEEDED else next(
                        (row.exit_code for row in observations if row.exit_code), None)
                    record["terminal"] = (state, code, [row.release_proof for row in observations])
                elif any(row.state in (StageState.FAILED, StageState.CRASHED) for row in observations):
                    record["stopping"] = True
                _write(path, record)
                if "terminal" not in record:
                    states = {row.state for row in observations}
                    state = (StageState.UNKNOWN if StageState.UNKNOWN in states else
                             StageState.STARTING if StageState.STARTING in states else StageState.RUNNING)
                    if self._allocator is not None:
                        self._allocator.mark_unknown(None, key, fence, state == StageState.UNKNOWN)
                    return ExecutionObservation(key, fence, state, ref)
            state, code, members = json.loads(canonical_json(record["terminal"]))
            absent = all(member["never_spawned"] for member in members)
            proof = ReleaseProof(key, fence, "ssh-gang:" + content_digest((ref, fence, members)),
                                 tree_terminated=not absent, never_spawned=absent)
            return ExecutionObservation(key, fence, StageState(state), ref, code, release_proof=proof)

    def reconcile(self, lookup: ExecutionLookup) -> ExecutionObservation:
        if self._gang_custody is None:
            return super().reconcile(lookup)
        return self._gang_observation(lookup)

    def cancel(self, target: ExecutionRef, fence: ExecutionFence) -> CancelReceipt:
        if self._gang_custody is None:
            return super().cancel(target, fence)
        observation = self._gang_observation(ExecutionLookup(target.invocation_key, fence, target), cancel=True)
        proof = observation.release_proof
        stopping_recorded = False
        if self._gang_custody is not None:
            with self._gang_custody.locked(target.invocation_key) as path:
                stored = _read(path)
                stopping_recorded = bool(stored and (stored.get("stopping") or "terminal" in stored))
        return CancelReceipt(
            True, delivered=stopping_recorded or observation.state == StageState.CANCELLED,
            termination_confirmed=proof is not None, evidence_ref=proof.evidence_ref if proof else None,
        )
