"""LoopLab compute adapters and hardware inventory providers."""

from .accelerators import (
    AMDRocmProvider, AcceleratorDevice, AcceleratorVendor, CPUProvider, GoogleTPUProvider,
    LocalInventoryProvider, NvidiaGPUProvider, SimulatedAcceleratorProvider,
)
from .allocator import GangResourceAllocator, PrefetchGroup, PrefetchTarget
from .cluster_adapters import (
    CommandExecutor, CommandResult, KubernetesComputeBackend, RayComputeBackend, SchedulerCommand,
    SlurmComputeBackend, SSHComputeBackend, SubprocessExecutor,
)
from .local_process import LocalProcessBackend, ProcessTelemetry
from .remote_worker import (
    CompositeComputeBackend, RemoteHTTPComputeBackend, WorkerHTTPApp, WorkerHTTPServer,
    load_worker_token, serve_worker, validate_host_id,
)
from .telemetry import assess_gpu_efficiency, parse_gpu_telemetry, profile_gpu, profile_gpu_json

__all__ = [
    "AMDRocmProvider", "AcceleratorDevice", "AcceleratorVendor", "CommandExecutor", "CommandResult",
    "CompositeComputeBackend", "CPUProvider", "GangResourceAllocator", "GoogleTPUProvider",
    "KubernetesComputeBackend", "LocalInventoryProvider", "LocalProcessBackend", "NvidiaGPUProvider",
    "PrefetchGroup", "PrefetchTarget", "ProcessTelemetry",
    "RayComputeBackend", "RemoteHTTPComputeBackend", "SchedulerCommand", "SimulatedAcceleratorProvider",
    "SlurmComputeBackend", "SSHComputeBackend", "SubprocessExecutor",
    "WorkerHTTPApp", "WorkerHTTPServer",
    "assess_gpu_efficiency", "load_worker_token", "parse_gpu_telemetry", "profile_gpu", "profile_gpu_json",
    "serve_worker", "validate_host_id",
]
