# 8-Port SPI, Domain Packs & Conformance Tests

LoopLab's microkernel (`looplab/core/`) communicates with infrastructure strictly
through eight stdlib `Protocol` ports (`looplab/core/ports.py`).

## 1. The 8 Kernel Ports (`looplab.core.ports`)
1. **`AuthorityStore`** (`looplab.authority_store`: `sqlite`, `postgres`) — Transactional command receipts, revisions, outbox, and restore incarnation fencing.
2. **`ArtifactStore`** (`looplab.artifact_store`: `local-cas`, S3 Parquet) — Content-addressed immutable blobs with full SHA-256 verification and namespace ACLs.
3. **`ComputeBackend`** (`looplab.compute_backend`: `local`, `slurm`, `k8s`, `ray`, `ssh`) — Fenced stage launch, observation, cancellation, and physical `ReleaseProof` custody.
4. **`ResourceAllocator`** (`looplab.resource_allocator`: `gang`) — Atomic single-host and multi-node split-gang leases (`1+3`, `2+2`, `10+10`), aging, and speculative prefetch planning.
5. **`IsolationProvider`** (`looplab.isolation_provider`: `profiles`) — `L0`..`L2-Blind-Vault` capability probing, boundary preparation, nonce attestation, and crash-persistent teardown.
6. **`KnowledgeStore`** (`looplab.knowledge_store`: `sqlite`) — Cross-domain `(namespace_id, entity_id)` graph, `Problem` lifecycle, 2-axis `Lesson`, and pre-retrieval ACL FTS5.
7. **`WaveExecutor` / `AgentBackend`** (`looplab.wave_executor`: `pool`; `looplab.agent_backend`: `exec`) — Quorum multi-agent waves with provider semaphores and process-group custody.
8. **`Publisher`** (`looplab.publisher`: `outbox`, `confluence`) — Human-approved `PublicationOutbox` with write-intent journaling and causal readback recovery.

## 2. External Domain Packs & Skills (`pyproject.toml`)
Keep project- or company-specific pipelines in your own repository and plug them into LoopLab via standard Python entry points:

```toml
[project.entry-points."looplab.packs"]
my-domain = "my_domain_pack:install"

[project.entry-points."looplab.skills"]
my-domain = "my_domain_pack.skills:load_skills"
```
- **Pack installer:** `def install(runtime: LocalRuntime) -> None` registers domain JSON schemas (`runtime.register_schema(schema_id, schema)`), custom blades, or event sinks.
- **Pack guide:** Export `AGENT_GUIDE: str` and `PACK_VERSION: str` on `my_domain_pack` so `ll guide --json` surfaces your pack automatically in `"packs"`.
- **Pack skills:** `load_skills() -> dict[str, str]` returns `{topic: skill_markdown}` exposed as `pack/<pack>/<topic>` in `ll guide --skills` and `ll guide --skill`.
- **Project-local skills (zero install):** Drop `<workspace>/.looplab/skills/<id>/SKILL.md` (with YAML frontmatter `name`, `description`, `roles`; max `64 KiB` per file, no symlinks).
- **Custom daemon composition:** Launch `ll ui --factory my_domain_pack.composition:from_env` (returning a configured `LocalRuntime`).

## 3. Port Conformance Suite (`ll port-test`)
Run contract verification against built-in or custom adapter classes:
```bash
ll port-test --help
ll port-test authority sqlite
ll port-test artifacts local-cas
```
