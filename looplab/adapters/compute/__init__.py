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
from .telemetry import assess_gpu_efficiency, parse_gpu_telemetry, profile_gpu, profile_gpu_json

__all__ = [
    "AMDRocmProvider", "AcceleratorDevice", "AcceleratorVendor", "CommandExecutor", "CommandResult",
    "CPUProvider", "GangResourceAllocator", "GoogleTPUProvider", "KubernetesComputeBackend",
    "LocalInventoryProvider", "LocalProcessBackend", "NvidiaGPUProvider", "PrefetchGroup", "PrefetchTarget",
    "ProcessTelemetry",
    "RayComputeBackend", "SchedulerCommand", "SimulatedAcceleratorProvider", "SlurmComputeBackend",
    "SSHComputeBackend", "SubprocessExecutor",
    "assess_gpu_efficiency", "parse_gpu_telemetry", "profile_gpu", "profile_gpu_json",
]
