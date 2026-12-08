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

__all__ = [
    "AMDRocmProvider", "AcceleratorDevice", "AcceleratorVendor", "CommandExecutor", "CommandResult",
    "CPUProvider", "GangResourceAllocator", "GoogleTPUProvider", "KubernetesComputeBackend",
    "LocalInventoryProvider", "LocalProcessBackend", "NvidiaGPUProvider", "PrefetchGroup", "PrefetchTarget",
    "ProcessTelemetry",
    "RayComputeBackend", "SchedulerCommand", "SimulatedAcceleratorProvider", "SlurmComputeBackend",
    "SSHComputeBackend", "SubprocessExecutor",
]
