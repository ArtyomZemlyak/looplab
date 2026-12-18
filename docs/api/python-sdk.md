# Python SDK & Runtime Primitives (`looplab`)

`looplab/core/` and `looplab/protocol/` are 100% Python stdlib (`0` third-party imports).

## 1. Local Runtime & Client (`looplab.bootstrap`, `looplab.clients.sdk`)
```python
from looplab.bootstrap import build_local_runtime
from looplab.clients.sdk import LoopLabClient

with build_local_runtime(state_dir, namespace_id="local", volatile_demo=True) as runtime:
    runtime.supervisor.start()
    client = LoopLabClient(runtime.service, runtime.owner)  # or LoopLabClient(unix_socket="...")
    client.start(
        create_spec={"study_id": "s1", "task_key": "cls"},
        domain="tabular",
        protocol={"eval_contracts": [{
            "eval_contract_id": "val", "closure_sha256": "v1",
            "release_id": "dev", "endpoint": "acc", "direction": "max",
        }]},
    )
    meter = client.status(study_id="s1")               # compact <=2 KiB dict
    full = client.status(study_id="s1", detail="full") # full AuthoritySnapshot wire dict
    reply = client.invoke("submit", {...})             # Reply(status: int, body: dict)
    settled = client.wait(targets=["a1b2c3d4"], timeout_s=30.0)
```
- `LoopLabClient` caches `(protocol_rev, driver_term)` fences per study and retries transient `retryable=True` transport errors automatically without poisoning `command_receipts`.

## 2. Multi-Arm & Stage DAGs (`looplab.runtime.multi_arm`, `looplab.runtime.stage_dag`)
- **`StageDAG.from_yaml(path, cache_dir=...)`** — Parse `looplab.stages/v1` YAML (`accelerators: {vendor, count, model, memory_mib, topology, gang, indices}`).
- **`plan_multi_arm(recipe)` -> `dict[str, tuple[StageSpec, ...]]`** — Compile `1..N` experimental arms (`ArmSpec` or JSON dict) across arbitrary topologies (`"1+3"`, `"3+1"`, `"2+2"`, `"10+10"`, `"cpu"`, `"nvidia"`, `"rocm"`, `"tpu"`), applying structured `override_argv_flags(argv, changes)` without shell injection and using `reserve_node` for cooperative host quietness.
- **`submit_multi_arm(client, recipe, *, workspace, forbid_dirty_git=False, submission_id=None)` -> `dict[str, Reply]`** — Snapshot `workspace` once and submit arms sequentially with deterministic per-arm idempotency keys (safe to retry without duplicates).

## 3. Compute & Telemetry (`looplab.adapters.compute`)
- **Inventory providers:** `LocalInventoryProvider`, `CPUProvider` (cgroup v1/v2 quota-aware), `NvidiaGPUProvider` (container `NVIDIA_VISIBLE_DEVICES` remap-aware), `AMDRocmProvider`, `GoogleTPUProvider`, `SimulatedAcceleratorProvider`.
- **Allocator & backends:** `GangResourceAllocator` (atomic split/multi-node gangs + anti-starvation aging), `LocalProcessBackend` (subreaper + unforgeable custody token), `SlurmComputeBackend`, `KubernetesComputeBackend`, `RayComputeBackend`, `SSHComputeBackend`.
- **Telemetry:** `profile_gpu_json(samples=5)` and `assess_gpu_efficiency(telemetry, min_sm_pct=40, min_vram_ratio=0.15)`.

## 4. Checkpoints, Pins, Stats, Review & Publish (`looplab.packs.*`)
- **`looplab.packs.upstream`:** `VerifiedCheckpointReceipt`, `inspect_fullstate_zip_metadata`, `verify_checkpoint`, `select_latest_verified_checkpoint`, `HybridContinuationPassport`, `validate_hybrid_continuation`, `ArtifactPinRegistry`, `sha256_manifest`, `verify_object_store_release`.
- **`looplab.packs.preflight`:** `ModelParamContract`, `load_param_contract`, `matches_contract`, `train_eval_contract_parity`, `packing_invariance`, `causal_cpu_gate`, `open_loop_capacity_gate`, `evaluate_yardstick_fidelity`.
- **`looplab.packs.trust`:** `paired_bootstrap(treatment, control, clusters=..., replicates=2000)`, `paired_scoring(control_rows, treatment_rows, ...)`, `AlphaSpendingLedger`, `holm_bonferroni`.
- **`looplab.packs.review`:** `PanelConfig`, `RoleProfile`, `ReviewPanel`, `ReviewQueue`, `role_output_verifier`, `verify_source`, `deep_research`.
- **`looplab.packs.publish`:** `RegistryJournal`, `PublicationBundleCoordinator`, `publication_draft`, `sync_mirrors`, `verify_attachments`, `update_memory`.
