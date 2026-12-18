---
name: compute-topologies
description: Allocate arbitrary CPU, single-host split GPU (1+3, 3+1, 2+2), multi-node (10+10), ROCm, or TPU topologies and audit hardware saturation.
roles: [driver, operator, architect]
---

# Compute Topologies, Cluster Backends & Hardware Efficiency

## 1. When to Use
Load this skill when configuring CPU/RAM quotas, asymmetric or symmetric GPU
gangs (`1+3`, `3+1`, `2+2`, `1+1+1+1`, `4gpu`, `8gpu`), multi-node cluster
topologies (`10+10`), non-NVIDIA accelerators (`amd`/`rocm`, `tpu`), cluster
schedulers (`Slurm`, `Kubernetes`, `Ray`, `SSH`), or auditing whether a running
training job is truly saturating hardware (`Healthy != Optimal`).

## 2. Canonical Commands & Recipes

### Flexible Topologies via CLI (`ll run` / `ll submit`)
```bash
# Pure CPU job respecting Linux cgroup v1/v2 quotas
CUDA_VISIBLE_DEVICES="" ll run --study-id s1 --topology cpu --cpus 8 --ram-mib 16384 \
  --cmd 'OMP_NUM_THREADS=8 python3 train_cpu.py'

# Asymmetric 1+3 split on a 4-GPU server (1 GPU pilot + 3 GPU gang concurrently)
ll run --study-id s1 --gpus 1 --cmd 'python3 pilot.py' --no-wait
ll run --study-id s1 --gpus 3 --cmd 'torchrun --nproc_per_node=3 train_ddp.py' --no-wait

# Coupled split-gang topology (e.g., 1+3 actor+learner, 2+2, or 10+10 across 2x10-GPU nodes)
ll run --study-id s1 --topology 1+3 --vendor nvidia --cmd 'python3 launch_actor_learner.py'
ll run --study-id s1 --topology 10+10 --vendor rocm --cpus 32 --ram-mib 131072 \
  --stages-file cluster_stages.yaml

# Quiet-host latency benchmark (reserves node cooperatively via reserve_node)
ll run --study-id s1 --gpus 1 --gpu-indices 0 --quiet-host --cmd 'python3 bench_p95.py'
```

### Declarative `looplab.stages/v1` YAML Resources
```yaml
api_version: looplab.stages/v1
stages:
  - id: train
    role: fit
    run: { argv: ["torchrun", "--nproc_per_node=4", "train.py"], env: { OMP_NUM_THREADS: "4" } }
    resources:
      cpu_cores: 16
      ram_mib: 65536
      accelerators: { vendor: nvidia, count: 4, model: A100, topology: "2+2" }
```

### Live Hardware Saturation Audit ("Healthy != Optimal")
```python
from looplab.adapters.compute import assess_gpu_efficiency, profile_gpu_json

telemetry = profile_gpu_json(samples=5)
report = assess_gpu_efficiency(telemetry, min_sm_pct=40, min_vram_ratio=0.15)
# Inspect report["warnings"] for low SM% (dataloader/GIL/sync stalls) or empty VRAM
```

## 3. Invariants & Guardrails
- **Two-pass gang placement:** `GangResourceAllocator` spreads multi-group
  topologies (`2+2`, `10+10`) across distinct NUMA islands or cluster nodes first,
  and automatically slices within a larger single-host pool when `1+3`, `3+1`, or
  `2+2` runs on one uniform multi-GPU host.
- **Container GPU remap safety:** `NvidiaGPUProvider` handles both bare-metal
  servers and `nvidia-container-toolkit` containers where `NVIDIA_VISIBLE_DEVICES=2,3`
  remaps visible device indices to `0,1`, preventing phantom `0`-GPU discovery.
- **Cgroup-honest CPU/RAM:** `CPUProvider` intersects physical cores/RAM with
  Linux cgroup v2 (`cpu.max`, `memory.max`) and v1 quotas to prevent container
  oversubscription and OOM kills.
- **Anti-starvation aging without deadlock:** Waiting large gangs age to block
  smaller opportunistic jobs, while `externally_busy` devices remain tracked so an
  unreachable total device count fails/waits honestly without wedging free GPUs.

## 4. Common Pitfalls & Recovery
- **`exclusive=True` vs `--quiet-host` on L0:** Physical `exclusive=True` requires
  an attested `L1`/`L2` isolation boundary (`412 ISOLATION_UNENFORCEABLE` on `L0`).
  For cooperative single-tenant benchmarks on `L0`, always use `--quiet-host`
  (`reserve_node=True`).
- **Low SM% (`<40%`) or Low VRAM (`<15%`) on long runs:** A non-crashing job is
  not automatically optimal. Check `ll status --telemetry` or `profile_gpu_json()`:
  eliminate Python GIL bottlenecks in data loaders, reduce per-step
  `cuda.synchronize()` / FUSE writes, enable fused `AdamW` / `TF32` / `torch.compile`,
  and use `topk` instead of full-vocabulary `argsort` during readout.

## 5. Related API References
- CLI resource flags (`--topology`, `--vendor`, `--cpus`, `--ram-mib`): [`docs/api/cli.md`](../../docs/api/cli.md)
- Cluster backends & telemetry SDK: [`docs/api/python-sdk.md`](../../docs/api/python-sdk.md)
