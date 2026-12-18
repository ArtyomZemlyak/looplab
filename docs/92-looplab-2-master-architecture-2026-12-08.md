# 92. LoopLab 2.0 — Master Architecture Specification & 10-Worker Build Contract (2026-12-08)

- **Status:** Canonical architecture specification for LoopLab 2.0 in the root `looplab/` package.
- **Current operator contract:** [Operator guide](operator-guide.md). The milestones below specify acceptance targets and describe the original build plan.
- **Scope:** Requirements `R1–R8`, the scientific and resource authority, the protocol, adapter ports and acceptance gates.
- **Core Thesis:**
  > **LoopLab 2.0 is a harness-agnostic scientific ML laboratory & DS Swiss-Army knife — a tiny, LLM-free deterministic Authority Microkernel surrounded by 8 swappable hexagonal ports, event/cron-driven scientific blades, and a FreeHand-native shell execution spectrum.** Use any coding agent (`Codex`, `Claude Code`, `Kimi`, `pi`, `dsh`, `Antigravity`, or raw `bash`) to think and write code; use LoopLab so every result is reproducible, resource-arbited, scientifically auditable, and resilient across agent, session, and harness swaps.

---

## 1. Executive Synthesis & Cross-Review Resolution Matrix

All eight Stage A reviewers independently inventoried all **631 Python files (350,369 LOC)** under `looplab/`, verified real v1 execution paths, executed embedded `v5.3` SQL DDL against in-memory SQLite, and audited the FreeHand paper (`arXiv:2612.02442`) against `R1–R8`. Their convergence exposed **14 critical contradictions and blind spots** that neither docs 90/91 nor `v5.3` caught individually. Every contradiction is resolved below into a single normative decision.

### 1.1 Four Strictly Orthogonal Control Axes

The single most important architectural law validated across all eight reviews: **never collapse scientific validity, execution provenance, OS isolation, and agent scaffolding into one "strictness" knob.**

| Axis | Values / Spectrum | Who controls it | Independent example |
|---|---|---|---|
| **1. Scientific Policy** | `exploratory` · `paired_gated` · `confirmatory_wave` · `lockbox_certified` | `Study` / `ProtocolRevision` | A 10-second CPU study can enforce exact paired statistics without LLM preflight. |
| **2. Execution Provenance** | `unmanaged_adopted` < `wrapped_observed` < `staged_verified` < `isolated_attested` | Authority Kernel (measured, never self-declared) | Raw `bash run.sh` yields useful observations without fabricating blind-judge guarantees. |
| **3. Isolation Contour** | `L0` · `L1` · `L1-Sealed` · `L2-Host` · `L2-Container` · `L2-Blind-Vault` (capability vector) | `IsolationProvider` + Deployment | A frontier model can run with FreeHand bash freedom *inside* `L2-Blind-Vault`. |
| **4. Agent Guidance Dial** | `freehand` · `advisory` · `strict` (model-tier adaptive) | Preset / `operator_agent` | Frontier models get concise meter + shell freedom; smaller models get guided step packets. |

### 1.2 Cross-Review Contradiction & Blind-Spot Resolution Matrix

| # | Conflict / Blind Spot Caught by Stage A Reviewers | Prior Spec Defect | Canonical LoopLab 2.0 Decision |
|---|---|---|---|
| **C1** | **Write Authority: `events.jsonl` vs Transactional SQL** (`all 8 reviewers`) | Docs 90/91 kept `events.jsonl` as write authority; `v5.3` used transactional SQLite | **Transactional SQL (`AuthorityStore`: SQLite WAL + `synchronous=FULL` locally, Postgres for clusters)** is the single write authority, committing events + command receipts + admission guards + resource/budget reservations + outbox obligations in **one atomic transaction**. `events.jsonl` is a deterministic, versioned export and v1 import format. |
| **C2** | **Backup Rollback Resurrecting Holdout Tickets & Leases** (`sol61_1`, `sol61_2`, `sol61_3`) | Local SQLite + async backup can roll back consumed Lockbox tickets and revoked leases after disk failure | Every restore allocates a new `store_incarnation_id`, fences all prior runner capabilities, and reconciles live executions before admitting new work. **Irreversible Lockbox disclosure accounting lives at a durable vault authority (or synchronous witnessed commit) outside async backup rollback.** |
| **C3** | **DB Idempotency ≠ Physical Exactly-Once Execution** (`sol61_1`, `sol61_2`, `sol62_1`, `sol62_3`) | Earlier docs conflated command-receipt dedup with physical process deduplication; lease expiry was treated like termination | Separate **control lease** (`driver_term`) from **physical occupancy** (`execution_fence`). Crash between commit and spawn enters explicit **`UNKNOWN`** state — occupancy is retained and no retry spawns until reconciled by `(invocation_key, process/scheduler_id, boot_id)` or verified cgroup/tree exit. |
| **C4** | **Owner Authority vs Isolated Worker Containment** (`all 8 reviewers`) | Docs 90/91 restricted external agents uniformly; conflicted with `R3` (`operator_agent` = user's hands) | Separate **administrative authority (`owner` capability)** from **isolated worker credentials** (`ll run --isolated`). `operator_agent` is NEVER blocked by stale driver/worker locks; mutations advance `protocol_rev++` and preserve old historical measurements under their pinned contract. Owner privileges cannot rewrite history or forge fresh blind evidence. |
| **C5** | **SQL `v5.3` DDL Rejects `Problem` & Dynamic Blades** (`astra6_1`, `sol61_1`, `sol62_1`, `sol62_3`) | In-memory SQLite tests proved `v5.3` hardcoded 6-kind `CHECK(kind IN (...))`, 11 cognitive kinds, 5 fixed phases, and `PRIMARY KEY(study_id, id)` trapping `Concept` | Replace ALL extension `CHECK` enums with **dynamic registry tables + `FOREIGN KEY`** (`entity_types`, `edge_types`, `edge_type_pairs`, `blade_registry`). Closed enums remain ONLY for genuine kernel lifecycle states. Global entities use `(namespace_id, entity_id)`; study/domain memberships are separate link tables. |
| **C6** | **Statistical Error Control: Adaptive Holm vs Sequential Alpha Spending** (`all 8 reviewers`) | Doc 90's "global Holm over everything shown to an adaptive researcher" does not establish prospective FWER; `v5.3` overclaimed unconditional FWER | Separate 3 inferential tiers: (1) `exploratory` (open validation, adaptive, no FWER claim), (2) `confirmatory_wave` (`SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT`: 5 embargoed waves `0.011+0.004+0.004+0.003+0.003 = 0.025`, valid conditional on embargo), (3) `final_lockbox` (one-shot fresh physical release `α = 0.025`, pre-read ticket burn). |
| **C7** | **Event-Stream Side Channels During Embargo** (`sol62_1`, `sol62_3`) | Embargoed waves can leak sealed results via early GPU release, cursor gaps, spend deltas, or follow-up obligations | During an embargoed confirmatory wave, **blind/suppress all result-dependent signals** (metrics, booleans, error kinds, progress, timings, spend deltas, follow-up obligations, UI deltas) until all wave slots settle or are invalidated. |
| **C8** | **Auto-Joining by `task_id` Alone** (`astra62_1`) | Doc 90's "auto-join by `task_id`" can merge unrelated scientific questions sharing a repo task name | Default join key is explicit **`study_id`** (or `(domain, task_id, study_key)`). Creating a new question opens a distinct `Study` inside the same `Campaign` while sharing global `Concept`s and `DatasetRelease` ledgers. |
| **C9** | **"Mandatory or Nonexistent" Too Coarse for CPU Probes** (`sol61_3`, `sol62_1`) | Doc 91 risked forcing heavy LLM cognition onto every 10-second CPU probe | Replace with **3-tier discipline**: (1) mandatory minimal accounting (identity, outcome, cost, artifact refs), (2) policy-selected scientific gates (`off | async | advisory | blocking | blocking_if`), (3) optional async cognitive assistance. |
| **C10** | **Historical `aborted` Reinterpretation Rejected** (`sol61_2`, `sol61_3`, `sol62_2`, `sol62_3`) | Docs 90/91 proposed reinterpreting v1 `aborted` runs with `report_generated` as `completed` | **Never silently rewrite history.** Keep `recorded_outcome = aborted` immutable; allow an explicit separate `historical_annotation = suspected_v1_finish_misclassification` only when corroborated. For v2, add positive intent `run_finish → run_finished(outcome=COMPLETED)`. |
| **C11** | **Reproduced v1 Code Bugs Not to Inherit** (`sol61_2`, `sol61_3`, `sol62_1`) | Verified in live repo: `trust/verifier_routing.py::route_after_verification(None)` returns `action='finalize', spent='clean', ran=False`; `search/graded_novelty.py::grade_novelty` rejects matching params before checking code; `tools/memora.py` ASCII-only tokenizer `[a-z0-9]+`; `search/archive.py` retains trust-flagged nodes | Fix all four cleanly in v2 packs: (1) distinct `NOT_RUN / PARTIAL / ABSTAINED / FAILED / CLEAN`; (2) novelty key binds `(code_closure_digest, applied_config_digest, semantic_intent)`; (3) Unicode-aware FTS5/Memora indexing with ACL lineage; (4) separate audit archive from certified breeding elite pool. |
| **C12** | **Kernel Scope: LLM-Free ≠ Overprivileged Monolith** (`astra62_1`, `sol61_2`, `sol61_3`) | Doc 90 still put NVIDIA discovery, CAS, sandbox, stats inside kernel | `looplab.core` imports **stdlib + generated protocol DTOs ONLY** (checked for direct, transitive, AND function-local imports — catching v1 `eval_stages.py:1877` `agentic_text`!). NVIDIA/ROCm/TPU discovery, SQLite/Postgres, CAS, Landlock, stats packs, and publishers live behind the **8 Hexagonal Ports**. |
| **C13** | **Knowledge Graph is Not Autopilot-Only** (`sol61_2`) | Doc 91 moved all Concepts/Claims into legacy Autopilot | External agents and FreeHand bash users need Concepts, Problems, Hypotheses, Lessons, Skills, and Novelty. Split: **Identity & accepted transitions → Core**; **Persistence/Retrieval → `KnowledgeStore` adapter**; **Tagging/Synthesis → Blade workers**. |
| **C14** | **SQLite WAL-Reset Bug & `/dev/shm` Hazard** (`sol61_3`, `astra6_1`) | Guide suggested `/dev/shm` for hot-path; old SQLite versions had WAL-reset corruption | Require **SQLite ≥ 3.45.x** (prefer ≥ 3.46+), local non-volatile SSD/NVMe (`synchronous=FULL`), reject FUSE/NFS/object-store/tmpfs for durable `AuthorityStore` hot-path unless caller opts into explicit `volatile_demo` mode. |

---

## 2. Domain Model, State Machines, Concurrency, Prefetch & Dynamic Scheduler

### 2.1 Core Authoritative Entities

All public and agent-facing schemas strictly avoid the ML-confusing term `epoch`. Revision and ownership identifiers use **`protocol_rev`**, **`driver_term`**, **`claim_rev`**, and internal **`execution_fence`**.

| Entity | Primary Key & Immutability | Responsibility |
|---|---|---|
| `Namespace` | `namespace_id` | Security, tenant, and ACL boundary for studies and global knowledge. |
| `Campaign` | `campaign_id` | Portfolio grouping linked studies under shared budget roots and dataset releases. |
| `Study` | `study_id` (`namespace_id`, `domain_id`, `campaign_id`) | One coherent scientific decision scope, active `protocol_rev`, driver seat, and baseline contract. |
| `ProtocolRevision` | `(study_id, protocol_rev)` — immutable | Seals `measurement_digest` (dataset release, splits, endpoint, direction, scorer closure, comparator, statistical family) **separately** from `admission_digest` (enabled blades, enforcement rules, isolation minimum, budgets) so administrative changes never falsely break statistical comparability. |
| `EvalContract` | `eval_contract_id` + `closure_sha256` — immutable | Pinned per experiment/attempt. Multiple contracts (`smoke`, `7-view`, `transfer`) may coexist in one study when allowed by `ProtocolRevision`. |
| `DatasetRelease` | `release_id` + `content_sha256` | Immutable physical evaluation population, split manifest, overlap attestations, and global Lockbox/alpha ledger anchor. |
| `Question` | `(namespace_id, question_id)` | Uncertainty the study seeks to resolve; budget root; bidirectionally linked to `Problem`. |
| `Hypothesis` | `(namespace_id, hypothesis_id)` | Falsifiable prediction, intended contrast, applicability scope, and parent `Question`/`Problem`. |
| `Card` | `card_id` + `card_rev` | Preparable unit of work implementing a `Hypothesis` (may spawn 1 or multiple pre-registered arms / replicates). Preparation never authorizes compute. |
| `Experiment` | `experiment_id` | Scientific arm freezing intervention, designated control, contrast, and pinned `EvalContract`. |
| `Attempt` | `attempt_id` (`experiment_id`, `attempt_no`) | One physical execution revision freezing source snapshot, applied config, seed, stage DAG, and `protocol_rev`. |
| `StageRun` | `(attempt_id, stage_id, run_no)` | One physical stage invocation (or `REUSED` cache hit backed by verified producer receipt). |
| `Obligation` | `obligation_id` | Unified work item (for driver, worker pool, blades, publishers, or human approval) with explicit `acceptance` contract. |
| `Guard` | `guard_id` | Scoped admission rule (`exact_repeat_block`, `kill_list_ban`, `budget_cap`, `embargo_hold`, `blade_barrier`) keyed by `(domain, scope)`. |

### 2.2 Exact Lifecycle State Machines

**1. Study Lifecycle** (honest terminal states — never conflate finish with abort):
```text
OPEN ──(pause)──▶ PAUSED ──(resume)──▶ OPEN
OPEN | PAUSED ──(run_finish)──▶ DRAINING ──(settled & reconciled)──▶ COMPLETED
OPEN | PAUSED | DRAINING ──(run_abort)──▶ ABORTING ──(terminated)──▶ ABORTED
OPEN | DRAINING ──(unrecoverable_authority_fault)──▶ FAILED_ADMIN (unresolved liabilities retained)
```
*Rule:* `COMPLETED` requires all required evidence and `must` obligations to settle, and all active executions and protected disclosures to reconcile. Pending non-blocking publications (`publish` obligation awaiting human approval) do not block `COMPLETED` unless `ProtocolRevision` explicitly declares publication as a completion barrier.

**2. Card Preparation Lifecycle** (supports speculative & parallel prefetch):
```text
DRAFT ──▶ PREPARING ──▶ PREPARED (backlog ready) ──(admit)──▶ ADMITTED ──▶ CONSUMED
               │              │
               └──(protocol_rev / upstream base changed)──▶ STALE ──(revalidate)──▶ PREPARING | CANCELLED
DRAFT | PREPARING | PREPARED | STALE ──(cancel / supersede)──▶ CANCELLED | SUPERSEDED
```

**3. Attempt & Stage Execution Lifecycle** (explicit `UNKNOWN` — never a synonym for failure):
```text
QUEUED ──▶ READY ──(grant + fence)──▶ STARTING ──▶ RUNNING ──▶ EXITED ──▶ {SUCCEEDED | FAILED | CANCELLED}
                                          │            │
                                          └──(crash/timeout/net loss)──▶ UNKNOWN ──(reconcile)──▶ RUNNING | EXITED | CRASHED
READY ──(verified cache hit)──▶ REUSED
QUEUED | READY ──(upstream failed / superseded)──▶ SKIPPED | SUPERSEDED | CANCELLED
```
*Orthogonal Result Axes on every Attempt (never collapse into 1 status string):*
- `execution_outcome`: `SUCCEEDED | FAILED | CRASHED | CANCELLED | UNKNOWN | REUSED`
- `measurement_validity`: `NOT_MEASURED | UNVERIFIED_SELF_REPORTED | VALID_OBSERVED | VALID_PROTECTED | INVALIDATED`
- `implementation_assessment`: `NOT_CHECKED | CLEAN | INERT_PATH | DEFECTIVE_IMPL | LEAKAGE_DETECTED`
- `scientific_assessment`: `PENDING | GO | KILL | INCONCLUSIVE | EXPLORATORY_ONLY | RETRACTED`
- `inferential_tier`: `EXPLORATORY | CONFIRMATORY_WAVE | FINAL_LOCKBOX`
- `provenance_level`: `UNMANAGED_ADOPTED | WRAPPED_OBSERVED | STAGED_VERIFIED | ISOLATED_ATTESTED`
- `isolation_attestation`: structured capability vector (Section 8.2)

**4. Obligation Lifecycle:**
```text
PENDING ──(claim, claim_rev++)──▶ CLAIMED ──▶ RUNNING ──(ack + acceptance PASS)──▶ SATISFIED
                                     │           ├──(retryable error)──▶ RETRY_WAIT ──▶ PENDING
                                     │           ├──(provider outage)──▶ NEEDS_BACKFILL
                                     │           └──(terminal error / ack reject)──▶ FAILED
PENDING | CLAIMED | RUNNING ──(protocol_rev invalidation / cancel)──▶ SUPERSEDED | CANCELLED
```

**5. First-Class `Problem` Lifecycle** (distinct from `Question`):
```text
SUSPECTED ──(evidence_ref)──▶ PROVEN ──(partial mitigation evidence)──▶ PARTIALLY_MITIGATED ──(predeclared criteria met)──▶ RESOLVED
SUSPECTED ──▶ DISMISSED     |     PROVEN ──(evidence revoked)──▶ RETRACTED     |     RESOLVED ──(regression evidence)──▶ REOPENED
```
*Rule:* `Problem` captures a reusable failure pattern; `ProblemOccurrence` binds it to a concrete `(study_id, experiment_id, attempt_id, dataset_release)` so fixing one implementation never falsely marks the global pattern resolved everywhere.

### 2.3 Concurrency, Leases, Launch Safety & Crash Recovery

| Revision / Fence | Mutated When | What It Invalidates | What Survives |
|---|---|---|---|
| `protocol_rev` | Owner amends study rules, scorer, data, or enabled blades | Affected `PREPARED` cards (marked `STALE`) and future admissions under old bindings | Already-admitted healthy running attempts keep their pinned `(protocol_rev, EvalContract)` |
| `driver_term` | Interactive driver or autopilot takes over decision seat (`driver_handoff`) | Old driver's uncommitted coordination commands (`409 STALE_DRIVER_TERM`) | Already-admitted executions, active worker claims, owner governance |
| `claim_rev` | Worker claims or reclaims an `Obligation` | Prior worker's right to `ack` that obligation (`409 STALE_CLAIM_REV`) | Other obligations and executions |
| `execution_fence` | Physical launch grant issued / reclaimed (internal monotonic token + `store_incarnation_id`) | Stale launcher's ability to spawn or settle physical work | Verified durable artifacts already sealed in CAS |

**Crash-Safe Launch Sequence & `UNKNOWN` Reconciliation:**
1. Authority transaction atomically records `execution_intent` (`invocation_key`, `request_digest`, `execution_fence`), reserves resources/budget, and writes outbox launch record.
2. Compute runner verifies `execution_fence`, prepares isolation boundary, writes pre-spawn local custody record (`boot_id`, `pid`, `start_time`, `cgroup_id` or `job_object_id` / remote `scheduler_job_id`), and launches.
3. If runner crashes or loses network between commit and confirmed launch (`UNKNOWN`), **physical occupancy stays retained** — allocator never double-books those accelerators.
4. On recovery, runner reconciles against native OS/cgroup/scheduler identity:
   - Live process found → re-attach observation (`RUNNING`).
   - Confirmed terminal exit + valid output manifest → commit outputs (`EXITED`), confirm tree dead, then release reservation.
   - Confirmed absent before spawn (scheduler/host proof) → release reservation cleanly.
   - Unverifiable after host reboot/outage → remains `UNKNOWN` until explicit operator recovery records unresolved risk.
5. **Clock Discipline:** Monotonic clocks for local elapsed timers; authority-server clock for lease expiry; UTC timestamps for audit; `boot_id` paired with monotonic values. Never trust worker-reported wall clocks to validate claim deadlines.
6. **Cancellation:** Records 3 distinct facts — `cancel_requested`, `cancel_delivered`, `termination_confirmed` — preserving explicit `checkpoint = not_collected` semantics.
7. **Restore Fencing:** Restoring an SQLite backup increments `store_incarnation_id`, rejects all pre-restore runner capabilities, reconciles live compute backends, and queries the independent vault/disclosure high-water mark before permitting any new launch or Lockbox reveal.

### 2.4 Parallel Card Prefetch (`prefetch_depth`) & Dynamic Multi-Slot Scheduler

To eliminate GPU/TPU idle gaps while agents ideate without repeating v1's unmeasured 21.5k-LOC speculation monolith:
- **Clean Decoupled Prefetch (`prefetch_depth`, default `0` for `classic-ml-fast`, `2–4` for `heavy-gpu-ddp`):**
  - While active slots execute on accelerators, the scheduler emits `Obligation(kind="prepare_card")` up to `max(0, prefetch_depth - count(PREPARED) - count(PREPARING))` using CPU-only / read-only ideation workers (`isolation.accelerators = none`).
  - Each preparing card gets its own isolated private workspace/worktree (never touching user `.git` or sibling cards).
  - **Selective Revalidation:** When a new champion lands or `protocol_rev` advances, only cards whose `depends_on` (`parent_attempt_id`, `measurement_digest`, `admission_digest`) changed flip to `STALE`; unaffected prepared cards stay `PREPARED` and dispatch in `< 1s` when a slot frees.
- **Dynamic Multi-Slot Scheduler:**
  - Models every resource pool via generalized `ResourceSpec` (CPU cores, RAM, accelerator vendor/model/count/memory, topology e.g. `gang: 2` for `2+2` DDP or `4` for 4-way DDP, `tpu_slice`, `slurm_partition`, `exclusive: bool`).
  - **Fairness & Anti-Starvation:** Deficit/aging queue prevents continuous `1-accelerator` jobs from starving `2+2` or `4-accelerator` gang requests; gang reservations are atomic all-or-nothing in canonical sorted resource ID order (deadlock-free).
  - **Backpressure:** Never mints extra `prepare_card` obligations solely to inflate utilization if budget remaining `< min_attempt_cost`, alpha budget is exhausted, or `plateau_detected` holds admission.

---

## 3. Unified 4+2 API Schema & Scientific/Resource Meter

### 3.1 One Canonical Schema → Four Parity-Tested Transports

All client surfaces are **generated from one canonical versioned schema** (`looplab/protocol/commands.py` → OpenAPI / JSON Schema):
1. **CLI (`ll`)** — primary ergonomic interface for agents in bash and humans (`--json` flag for machine output, compact human+meter output by default).
2. **Python SDK (`looplab.clients.sdk`)** — primary interface for scripted experiment drivers (`run-*.py`), automatically handling retries, idempotency keys, and `driver_term` fencing invisibly.
3. **Zero-dep Stdlib MCP Server (`ll mcp`)** — exposes the exact same 6 verbs over JSON-RPC 2.0 stdio with zero external SDK dependencies (solving v1's `mcp` import failure).
4. **Local HTTP Control Plane (`ll serve`)** — peer-authenticated Unix socket / loopback TLS HTTP API backing UI, remote workers, and out-of-process extensions.

**Parity Guarantee:** A single contract test suite executes the exact same golden command corpus across CLI, SDK, stdlib MCP, and HTTP and asserts byte-equivalent canonical receipts and error codes.

### 3.2 Exact 4 Write + 2 Read Verbs (Discriminated Typed Commands)

| Verb | Type | Signature & Discriminated Variants | Built-in Automatic Behaviors |
|---|---|---|---|
| **`start`** | Write | `start(study_id \| create_spec, domain, protocol?, preset?, mode="interactive" \| "isolated", takeover=False)` | Opens or joins explicit `study_id` (no accidental cross-question collision), initializes `protocol_rev=1`, acquires `driver_term`, applies preset (`classic-ml-fast` / `heavy-gpu-ddp` / custom). |
| **`submit`** | Write | `submit(study_id, kind="card" \| "artifact" \| "experiment" \| "eval" \| "amend" \| "adopt", payload, idempotency_key?)` | Single typed write funnel with discriminated payloads: freezes immutable source/config snapshot, enforces `Kill-List` & `blocking` blades, reserves resources via `ResourceAllocator`, launches & runs protected `host_scorer`, **auto-runs paired comparison** on settlement when control is declared, **auto-records scoped `KILL` / `REFUTED_DESIGN_INSTANCE`**. Owner `kind="amend"` advances `protocol_rev++` without driver lock block. |
| **`ack`** | Write | `ack(obligation_id, claim_rev, status="ok" \| "partial" \| "failed", envelope, payload)` | Closes any `Obligation` (`prepare_card`, `research_wave`, `blade_verdict`, `publish`, `human_approval`), validating `TaskEnvelope` + `output.schema.json` + declared `acceptance` (`kernel_recompute`, `schema+readback`, `wave_manifest`, `human_approval`). |
| **`finish`** | Write | `finish(study_id, intent="complete" \| "abort", summary, fact_refs, findings?, force_reason?)` | Positive `intent="complete"` emits `run_finish → run_finished(outcome=COMPLETED)` (honest completion!). Computes study summary family stats, binds every claim to `fact_id` (unreferenced claims tagged `exploratory`), creates `Obligation(kind="publish", status="awaiting_approval")` if publishers configured. |
| **`status`** | Read | `status(study_id?, detail="meter" \| "full", cursor?)` | Default `detail="meter"` is **hard-capped at `≤ 2,048` UTF-8 bytes** (FreeHand-style Scientific & Resource Meter, §3.3). Never mutates queue/state. |
| **`next` / `wait`** | Read / Block | `next(study_id?, kinds?, claim=False, timeout_s=0)` / `wait(targets, after_cursor?, timeout_s=120)` | `next(claim=False)` peeks next `Obligation` without mutation; `next(claim=True)` atomically claims with `claim_rev` + TTL lease. `wait` blocks/long-polls reactively until target attempt, stage, wave, or obligation settles — eliminating `Start-Sleep` polling. |

Additional local commands include `ll wrap`, `ll adopt`, `ll stage`, `ll run`, `ll pipeline`, `ll recover-local`, `ll port-test`, `ll guide`, `ll serve` and `ll ui`. Submit a signed vault disclosure through the `protected_disclosure` submission kind.

### 3.3 The `≤ 2 KiB` FreeHand Scientific & Resource Meter (`ll status`)

Every compact `status` and terminal `wait` reply returns a deterministic, byte-bounded JSON/text footer (**guaranteed `<= 2,048` UTF-8 bytes** even with 1,000+ experiments via bounded truncation with overflow counts):

```json
{
  "study": "seq_ranking", "domain": "recsys", "state": "OPEN",
  "protocol_rev": 4, "driver_term": 2, "mode": "isolated:L2-Host",
  "guidance": "freehand", "provenance": "isolated_attested",
  "resources": {"pool": "4xGPU-80G", "active": "1+3", "free_slots": 0, "gpu_h_spent": 14.2, "gpu_h_cap": 40.0, "usd_spent": 18.4, "usd_cap": 100.0},
  "science": {"attempts": 19, "best": {"id": "a14", "metric": 0.7412, "delta_vs_ctrl": "+0.0184", "ci95": "[+0.009,+0.027]", "tier": "exploratory"}, "alpha_waves_left": "4/5 (0.014)", "lockbox": "sealed (0.025)"},
  "resumable": [{"attempt": "a14", "stages_cached": ["prep", "fit"], "next": "eval"}],
  "guards": {"kill_list_active": 3, "open_problems": ["P-07:cold_start_cal"], "blocking_gates": 2},
  "queue": {"prepared_cards": 2, "pending_obligations": [{"id": "ob-41", "kind": "research_wave", "class": "should"}]},
  "next_hint": "a15_ctrl and a16_treat running (eta 18m); run `ll wait a15 a16` or prepare next card."
}
```

### 3.4 Canonical Error Taxonomy

Every transport returns structured typed errors (never raw tracebacks):
- `400 INVALID_REQUEST` (schema violation, unsafe expression, malformed manifest)
- `401 UNAUTHENTICATED` / `403 FORBIDDEN_CAPABILITY` (worker attempting owner mutation or unauthorized namespace/ACL read)
- `409 STALE_DRIVER_TERM` / `409 STALE_CLAIM_REV` / `409 PROTOCOL_REV_CONFLICT` / `409 IDEMPOTENCY_PAYLOAD_MISMATCH`
- `412 ISOLATION_UNENFORCEABLE` (requested `--isolated` tier cannot be attested on host)
- `422 ADMISSION_REFUSED` (scoped `Kill-List` hit, budget exhausted, blocking blade failed, missing required `fact_refs` — always includes exact `guard_id`, `evidence_ref`, and owner override instructions where permitted)
- `423 RESOURCE_BUSY` / `423 LOCKBOX_EXHAUSTED` / `423 EMBARGO_ACTIVE`
- `503 EXECUTION_UNKNOWN` (requires reconciliation before any retry)

---

## 4. FreeHand-Native Execution, Universal Bash, Stage DAG & Resumability

Grounded in *FreeHand: The Bitter Lesson Comes to Agent Harnesses* (`arXiv:2612.02442`: +5.1 pts and −49.2% cost for frontier models with ~200-word prompt + bash + editable context + live resource meter, reversing for lower-tier models), LoopLab 2.0 makes **ordinary bash a first-class citizen** without ever falsifying scientific provenance.

### 4.1 Seamless 3-Tier Execution Spectrum (Raw Bash Never Corrupts LoopLab)

| Tier | How Agent Runs It | Provenance Class | What LoopLab Guarantees | Honest Limits |
|---|---|---|---|---|
| **Tier A: Out-of-Band Raw Bash** | `bash run.sh` (or `python train.py`) directly in shell; reconciled via `ll adopt <dir\|pid>`, opt-in drop-folder `.looplab/drop/<id>.ready.json`, or opt-in env shim | `UNMANAGED_ADOPTED` | Never corrupts authority state (candidate cannot write authority DB). Indexes logs/metrics/artifacts in CAS, links to Knowledge Graph, surfaces external GPU occupancy so managed jobs avoid colliding, enables **independent protected rescoring** of frozen predictions, and allows staged continuation. | No retroactive pre-registration, no retroactive isolation, no proof labels were unseen; metrics stored strictly as `self_reported` until independently rescored. `ll adopt <pid>` starts observe-only until full process-tree custody is proven. |
| **Tier B: Wrapped & Staged Bash** | `ll wrap -- bash run.sh` or `ll submit --stages stages.yaml` (plain bash scripts inside stages) | `WRAPPED_OBSERVED` / `STAGED_VERIFIED` | One unified authority ledger. Captures immutable source snapshot, applied config, stdout/stderr, process-tree supervision, GPU allocation, **content-addressed stage caching**, and `--resume-from <stage>`. Shell pipes, loops, `torchrun`, and custom scripts stay 100% normal bash. | Same-UID `L1` trust boundary unless `--isolated` is enabled. No global monkeypatching of system `bash`/`python`/`torchrun`; optional env helpers (`LOOPLAB_RUN_ID`, `LOOPLAB_STAGE_TOKEN`, `LOOPLAB_OUT_DIR`) are explicit, scoped, and recursion-safe. |
| **Tier C: Managed Isolated Contour** | `ll run --study-id STUDY --isolated --stages-file stages.yaml` | `ISOLATED_ATTESTED` | Same bash stage payload + certified `L1-Sealed` / `L2-Host` / `L2-Container` / `L2-Blind-Vault` containment, blind `host_scorer`, `Lockbox`, gang scheduling, speculative prefetch, and confirmatory alpha waves. | Refuses launch fail-closed (`412 ISOLATION_UNENFORCEABLE`) if host cannot certify requested isolation capabilities. |

### 4.2 Default First-Class Stage DAG & Resumability (`prep → train → eval → post`)

Every managed experiment uses a declarative Stage DAG (defaulting to `prep → train → eval → post`, or arbitrary custom stages) AND imperative shell helpers inside bash scripts:

```yaml
# stages.yaml — plain bash scripts as stage payloads
api_version: looplab.stages/v1
stages:
  - id: prep
    role: prepare
    run: { argv: ["bash", "scripts/prep.sh"], cwd: "." }
    inputs: { dataset: "release:bench_v3", config: "tree:configs/prep.yaml" }
    outputs: { features: "out/features/" }
    resources: { cpu_cores: 8, ram_mib: 16384 }
    timeout_s: 900
    cache: hermetic               # hermetic | declared | disabled
  - id: train
    role: fit
    needs: [prep]
    run: { argv: ["bash", "scripts/train_ddp.sh"], cwd: "." }
    inputs: { features: "stage:prep/features", config: "tree:configs/train.yaml", code: "tree:src/" }
    outputs: { weights: "out/weights/", predictions: "out/preds.parquet" }
    checkpoint: { dir: "out/ckpt/", format: "ddp-shards-v1", verify: "manifest_sha256" }
    resources: { accelerators: { vendor: "nvidia", count: 2, gang: true }, ram_mib: 65536 }
    timeout_s: 14400
    cache: declared
  - id: eval
    role: score                   # protected authority-owned stage in --isolated mode
    needs: [train]
    evaluator_ref: "contract:eval_7view_v3"
    inputs: { predictions: "stage:train/predictions" }
    resources: { cpu_cores: 8, ram_mib: 16384 }
    timeout_s: 1200
    cache: hermetic
  - id: post
    role: postprocess
    needs: [eval]
    run: { argv: ["bash", "scripts/render_plots.sh"], cwd: "." }
    outputs: { figures: "out/figures/" }
    resources: { cpu_cores: 2, ram_mib: 4096 }
    timeout_s: 300
    cache: disabled
```

**Shell Helpers for Imperative Staging Inside Any Bash Script:**
- `ll stage begin <stage_id>` — marks stage start, returns resolved input paths & output dir.
- `ll stage checkpoint <path> --step <N> --meta <json>` — atomically verifies & registers a durable checkpoint manifest in CAS (never assumes checkpoint saved on crash/abort!).
- `ll stage done <stage_id> --outputs <manifest.json>` — seals stage outputs by full-byte SHA-256 into CAS so downstream stages or future retries can reuse them.

**Safe Content-Addressed Stage Cache & Resumability (fixing v1 `stage_dag.py` vs `stage_identity.py` clash):**
- **Cache Key:** `SHA256(stage_spec, full_byte_digests(all_declared_inputs), code_closure_digest, env_digest, container_or_runtime_digest, protocol_rev.measurement_digest)`.
- **Hermeticity Rule:** Never sample large files or key solely on declared CLI params (which caused 4/7 wrong cache hits in v1 `stage_identity.py` commentary!). If a stage runs on an unconstrained open workspace or declares `cache: disabled`, it is **never silently cached** — explicit `REUSED` requires a valid immutable producer receipt and verified CAS bytes.
- **Stage Resume:** `ll run --study-id STUDY --detached --stages-file stages.yaml --resume-of PREVIOUS --resume-from eval` can reuse eligible local stages. Managed score-only evaluation uses `submit(kind=eval)` and the settled producer's artifact manifest — **score-only retries or post-processing fixes cost 0 GPU-seconds!**

### 4.3 Concise FreeHand Onboarding (`ll guide` / `SKILL.md`) & Model-Tier Adaptive Dial

**`ll guide` outputs a crisp ~250-word operational contract** (never a 1,629-line wall of prose):
- *Quick 10-second debug/probe?* Run plain `bash` freely; if useful, `ll adopt <dir>` indexes it.
- *Real experiment?* Run `ll wrap -- bash train.sh` or `ll submit --stages stages.yaml` to unlock GPU slot leasing, stage caching, `--resume-from <stage>`, automatic baseline comparison, Kill-List checks, and global memory search.
- *Rules of thumb:* Keep scripts stage-clean (`prep`, `train`, `eval`, `post`), write checkpoints via `ll stage checkpoint`, emit row-level predictions as Parquet for paired bootstrap, read the `<= 2 KiB` meter on every `ll status`/`ll wait`, never poll with `sleep` (use `ll wait`).

**Model-Tier Adaptive Scaffolding Dial (`guidance` preset):**
- `freehand` *(frontier models, e.g. Opus/Carbon/GPT-6.2)*: ~250-word `ll guide`, minimal meter footer, shell freedom, zero unsolicited procedural lectures; hard scientific/isolation gates still enforced outside the prompt.
- `advisory` *(mid-tier / collaborative)*: adds `next_hint` action templates, active `Problem`/`Kill-List` snippets, and non-blocking preflight advice.
- `strict` *(smaller/weaker models or unattended cheap loops)*: explicit `Obligation` step packets with scoped file lists, `output.schema.json`, and blocking pre-run syntax/leakage/activation checks.

---

## 5. Hexagonal 8-Port SPI, Discovery & Contract Test Kit

`looplab.core` imports **ONLY Python stdlib and generated immutable DTOs from `looplab.protocol`** (enforced by CI AST check covering top-level, transitive, AND function-local imports, plus importing the installed core wheel in a clean virtualenv lacking LLM SDKs, FastAPI, NumPy, PyArrow, or SQLAlchemy).

All 8 Ports are **capability families** with narrow, composable `Protocol` interfaces, typed `capabilities()` negotiation, and zero leaked DB connections, ORM sessions, vendor SDK objects, or untrusted callbacks.

### 5.1 Canonical Python `Protocol` Definitions (`looplab/core/ports.py`)

```python
from __future__ import annotations
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import AbstractContextManager
from typing import BinaryIO, Protocol, TypeVar

from looplab.protocol.dto import (
    AccessContext, ActionKey, AgentCapabilities, AgentInvocation, AgentInvocationRef,
    AgentObservation, AllocationPlan, AllocationRef, AllocationSnapshot, ApprovedPublication,
    ArtifactMetadata, ArtifactReceipt, ArtifactRef, AuthorityEvent, AuthorityQuery,
    AuthoritySnapshot, AuthorityTime, BladeRevision, BladeSelection, BlobPut, BlobSpec,
    BoundaryPlan, BoundaryReceipt, BoundaryRef, ByteRange, CancelGrant, CancelReceipt,
    ChangePage, ClaimToken, CommandKey, CommandReceipt, CommitPlan, CommitReceipt,
    ComputeCapabilities, Cursor, DeliveryBatch, DeliveryReceipt, EditorialBatch,
    EventPage, ExecutionFence, ExecutionGrant, ExecutionLookup, ExecutionObservation,
    ExecutionRef, FixtureRef, FrozenManifest, GraphPage, GraphQuery, InventorySnapshot,
    IsolationAttestation, IsolationCapabilities, IsolationRequest, LaunchReceipt, LockScope,
    MaterializationReceipt, MaterializationTarget, NoPlacement, OwnerGrant, Page,
    PlacementRequest, PolicySnapshot, PoolRef, ProjectionBatch, ProjectionReceipt,
    ProjectionWatermark, PublicationReceipt, PublicationTarget, ReadbackReceipt,
    ReleaseProof, ReleaseReceipt, RemoteRevision, ReservationReceipt, ReservationRef,
    ResourceSpec, RetrievalPage, RetrievalQuery, StoreHealth, SyncCursor, SyncIntent,
    SyncReceipt, TeardownReceipt, TestReport, Trigger, VerifiedBundle, WaveOrder,
    WaveReceipt, WaveRef,
)

T = TypeVar("T")

# --- PORT 1: AuthorityStore (SQLite WAL default; Postgres cluster parity) ---
class AuthorityView(Protocol):
    def get_snapshot(self, query: AuthorityQuery) -> AuthoritySnapshot: ...
    def get_receipt(self, key: CommandKey) -> CommandReceipt | None: ...

class AuthorityStore(Protocol):
    def capabilities(self) -> dict[str, bool]: ...
    def transact(
        self,
        scopes: LockScope,
        apply: Callable[[AuthorityView, AuthorityTime], CommitPlan],
    ) -> CommitReceipt: ...
    def snapshot(self, query: AuthorityQuery, access: AccessContext) -> AuthoritySnapshot: ...
    def events(self, cursor: Cursor | None, limit: int, access: AccessContext) -> EventPage: ...
    def health(self) -> StoreHealth: ...

# --- PORT 2: KnowledgeStore + KnowledgeSync (SQLite+FTS5+Memora; Wiki/Obsidian/Confluence KB) ---
class KnowledgeStore(Protocol):
    def capabilities(self) -> dict[str, bool]: ...
    def apply(self, batch: ProjectionBatch, expected: ProjectionWatermark) -> ProjectionReceipt: ...
    def query(self, query: GraphQuery, access: AccessContext) -> GraphPage: ...
    def search(self, query: RetrievalQuery, access: AccessContext) -> RetrievalPage: ...
    def watermark(self, namespace_id: str) -> ProjectionWatermark: ...

class KnowledgeSync(Protocol):
    def capabilities(self) -> dict[str, bool]: ...
    def pull(self, cursor: SyncCursor | None, limit: int, access: AccessContext) -> ChangePage: ...
    def push(self, batch: EditorialBatch, key: ActionKey) -> SyncReceipt: ...
    def readback(self, target: PublicationTarget) -> RemoteRevision: ...

# --- PORT 3: ArtifactStore (Local BinaryCAS + Parquet per_query; S3/NFS/Iceberg) ---
class ArtifactStore(Protocol):
    def capabilities(self) -> dict[str, bool]: ...
    def put(self, spec: BlobPut, chunks: Iterable[bytes], access: AccessContext) -> ArtifactReceipt: ...
    def stat(self, ref: ArtifactRef, access: AccessContext) -> ArtifactMetadata | None: ...
    def open(self, ref: ArtifactRef, span: ByteRange | None, access: AccessContext) -> AbstractContextManager[BinaryIO]: ...
    def verify(self, ref: ArtifactRef, access: AccessContext) -> ArtifactReceipt: ...
    def materialize(self, ref: ArtifactRef, target: MaterializationTarget, access: AccessContext) -> MaterializationReceipt: ...

# --- PORT 4: ResourceAllocator + ComputeBackend (CPU/NVIDIA/ROCm/TPU/Slurm/K8s/Ray/SSH; 0 CUDA in kernel) ---
class ResourceAllocator(Protocol):
    def inventory(self, pool: PoolRef) -> InventorySnapshot: ...
    def plan(self, request: ResourceSpec, inventory: InventorySnapshot) -> AllocationPlan | NoPlacement: ...
    def reserve(self, plan: AllocationPlan, key: ActionKey) -> ReservationReceipt: ...
    def reconcile(self, ref: ReservationRef) -> AllocationSnapshot: ...
    def release(self, ref: ReservationRef, proof: ReleaseProof) -> ReleaseReceipt: ...

class ComputeBackend(Protocol):
    def capabilities(self) -> ComputeCapabilities: ...
    def launch(self, grant: ExecutionGrant) -> LaunchReceipt: ...
    def reconcile(self, lookup: ExecutionLookup) -> ExecutionObservation: ...
    def cancel(self, target: ExecutionRef, fence: ExecutionFence) -> CancelReceipt: ...

# --- PORT 5: IsolationProvider (L0 / L1 / L1-Sealed / L2-Host / L2-Container / L2-Blind-Vault) ---
class IsolationProvider(Protocol):
    def probe(self, request: IsolationRequest) -> IsolationCapabilities: ...
    def prepare(self, plan: BoundaryPlan, key: ActionKey) -> BoundaryReceipt: ...
    def attest(self, boundary: BoundaryRef, nonce: str) -> IsolationAttestation: ...
    def destroy(self, boundary: BoundaryRef, fence: ExecutionFence) -> TeardownReceipt: ...

# --- PORT 6: AgentBackend + WaveExecutor (Open YAML/plugin + optional 6+6 looplab-worker-pool) ---
class AgentBackend(Protocol):
    def capabilities(self) -> AgentCapabilities: ...
    def invoke(self, request: AgentInvocation, key: ActionKey) -> AgentObservation: ...
    def observe(self, ref: AgentInvocationRef) -> AgentObservation: ...
    def cancel(self, ref: AgentInvocationRef, claim: ClaimToken) -> CancelReceipt: ...

class WaveExecutor(Protocol):
    def dispatch(self, order: WaveOrder, key: ActionKey) -> WaveRef: ...
    def observe(self, wave: WaveRef) -> WaveReceipt: ...
    def cancel(self, wave: WaveRef, claim: ClaimToken) -> CancelReceipt: ...

# --- PORT 7: EventSink + Publisher (Out-of-process scoped tokens: MLflow, Confluence, W&B, Webhooks) ---
class EventSink(Protocol):
    def deliver(self, batch: DeliveryBatch, key: ActionKey) -> DeliveryReceipt: ...

class Publisher(Protocol):
    def publish(self, plan: ApprovedPublication, key: ActionKey) -> PublicationReceipt: ...
    def readback(self, target: PublicationTarget) -> ReadbackReceipt: ...

# --- PORT 8: BladeRegistry (Dynamic DB tables + FK; ZERO hardcoded SQL CHECK enums) ---
class BladeRegistry(Protocol):
    def install(self, bundle: VerifiedBundle, actor: OwnerGrant) -> BladeRevision: ...
    def resolve(self, selection: BladeSelection) -> FrozenManifest: ...
    def match(self, trigger: Trigger, policy: PolicySnapshot) -> tuple[FrozenManifest, ...]: ...
    def selftest(self, revision: BladeRevision, corpus: FixtureRef) -> TestReport: ...
```

### 5.2 Plugin Discovery, Security Boundary & Contract Test Kit (`ll port-test`)

- **Safe Discovery (zero untrusted import during discovery):**
  - Discovers descriptors from Python `importlib.metadata.entry_points(group="looplab.<port>")`, installed manifest descriptors, and local YAML/Python module manifests.
  - **Manifest metadata is parsed declaratively WITHOUT importing candidate Python code** until capability policy authorizes loading.
- **Two-Tier Extension Security (non-authority vs authority):**
  - **Non-Authority Extensions** (`EventSink`, `Publisher`, `KnowledgeSync`, `ComputeBackend` remote workers, `AgentBackend`/`WaveExecutor` workers): run **out-of-process** via public API with narrow scoped tokens (`read_events`, `ack:publish`, `claim:compute`, `claim:wave`). An agent can write & attach one in minutes with **0 kernel edits**.
  - **Authority Plugins** (in-process pure-function `validators`, `host_scorer`, `rulepacks`): installed **only by `owner`** outside any agent-writable workspace tree, pinned by `SHA-256` inside `ProtocolRevision.measurement_digest` / `admission_digest`, and required to pass `selftest` (positive + negative cases).
- **Contract Test Kit (`ll port-test <port> <adapter>`):**
  - Ships as a dedicated package `looplab/port_test/` with deterministic conformance & fault-injection suites for ALL 8 ports:
    - `AuthorityStore`: idempotent retry under same `CommandKey`, mismatch refusal (`409`), serialization-failure retry (Postgres parity), restore-incarnation fencing, zero-FUSE hot-path enforcement, crash-between-commit-and-outbox recovery.
    - `KnowledgeStore` / `KnowledgeSync`: monotonic watermark guard (rejects backwards watermark!), pre-retrieval ACL enforcement (private alias/count leak test), global concept cross-domain join, optimistic push conflict + readback verification.
    - `ArtifactStore`: full-byte SHA-256 verification, corrupted-blob refusal, private non-writable materialization (cannot mutate CAS through hardlink), Parquet `per_query` row alignment check.
    - `ComputeBackend` / `ResourceAllocator`: gang all-or-nothing reservation (`2+2`, `4`), anti-starvation aging, `UNKNOWN` retention on crash, no double-allocation across concurrent processes, vendor-neutral `ResourceSpec` (CPU/NVIDIA/ROCm/TPU simulator).
    - `IsolationProvider`: negative read/write/device/network probes; fail-closed refusal (`412`) when requested capability cannot be enforced.
    - `AgentBackend` / `WaveExecutor`: per-provider concurrency semaphore, 429 retry/jitter, quorum completion with 2 hung workers killed cleanly (`kill-tree`), `CUDA_VISIBLE_DEVICES=""` enforced, `WaveManifest` family-diversity attestation.
    - `EventSink` / `Publisher`: idempotent redelivery, optimistic `base_version` conflict, mandatory `human_approval` gate before publish, `readback` SHA-256 mismatch → `partial`/`failed`.
    - `BladeRegistry`: dynamic kind registration without DDL edit, invalid manifest rejection, positive+negative `selftest` enforcement, version pin immutability.

---

## 6. Complete Storage DDL & Data Schemas (`AuthorityStore`, `KnowledgeStore`, `ArtifactStore`)

### 6.1 `authority.sqlite` (SQLite ≥ 3.45 WAL) & PostgreSQL Parity

**Durability & Hot-Path Contract:**
- **Local Default (`sqlite`):** Persistent local SSD/NVMe (`PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;`). Startup probes filesystem type and **refuses FUSE, NFS, CIFS, object-store mounts, and `/dev/shm`** for durable authority unless the operator explicitly starts in `volatile_demo` mode (`L0`). Asynchronous backup snapshots run in a separate process using `sqlite3.Connection.backup()` and record `store_incarnation_id`.
- **Cluster Parity (`postgres`):** Equivalent observable state machine using canonical sorted row locking (`SELECT ... FOR UPDATE`) or `SERIALIZABLE` with bounded retry on SQLSTATE `40001`/`40P01`, unique constraints as final idempotency defense, and transaction-scoped advisory locks (`pg_advisory_xact_lock`) — never session-only locks as sole fence.
- **Migrations:** Expand → Backfill → Verify → Switch → Retire; single migration owner; older writers fail closed against incompatible schema major versions.

```sql
-- ============================================================================
-- LOOPLAB 2.0 AUTHORITY STORE DDL (SQLite 3.45+ WAL / PostgreSQL parity)
-- Zero hardcoded extension CHECK enums: dynamic kinds use registry FKs.
-- Closed CHECK constraints exist ONLY for kernel-owned lifecycle states.
-- ============================================================================

CREATE TABLE schema_meta (
    key                 TEXT PRIMARY KEY,
    value               TEXT NOT NULL
); -- stores schema_version, store_incarnation_id, created_at_utc

CREATE TABLE namespaces (
    namespace_id        TEXT PRIMARY KEY,
    policy_ref          TEXT NOT NULL,
    created_at_utc      TEXT NOT NULL
);

CREATE TABLE campaigns (
    campaign_id         TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    name                TEXT NOT NULL,
    budget_root_id      TEXT NOT NULL,
    created_at_utc      TEXT NOT NULL
);

CREATE TABLE studies (
    study_id            TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    campaign_id         TEXT REFERENCES campaigns(campaign_id),
    domain_id           TEXT NOT NULL,
    task_key            TEXT NOT NULL,
    state               TEXT NOT NULL CHECK (state IN ('OPEN','PAUSED','DRAINING','COMPLETED','ABORTING','ABORTED','FAILED_ADMIN')),
    active_protocol_rev INTEGER NOT NULL DEFAULT 1,
    active_driver_term  INTEGER NOT NULL DEFAULT 0,
    preset_id           TEXT NOT NULL DEFAULT 'classic-ml-fast',
    guidance_dial       TEXT NOT NULL DEFAULT 'freehand' CHECK (guidance_dial IN ('freehand','advisory','strict')),
    created_at_utc      TEXT NOT NULL,
    updated_at_utc      TEXT NOT NULL
);

CREATE TABLE protocol_revisions (
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    protocol_rev        INTEGER NOT NULL,
    measurement_digest  TEXT NOT NULL, -- dataset, splits, scorer closure, endpoint, comparator, alpha policy
    admission_digest    TEXT NOT NULL, -- enabled blades, enforcement, isolation floor, budgets
    manifest_blob_ref   TEXT NOT NULL, -- immutable CAS ref to full ProtocolRevision JSON
    author_principal    TEXT NOT NULL,
    reason              TEXT NOT NULL,
    created_at_utc      TEXT NOT NULL,
    PRIMARY KEY (study_id, protocol_rev)
);

CREATE TABLE driver_leases (
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    driver_term         INTEGER NOT NULL,
    holder_principal    TEXT NOT NULL,
    holder_session_id   TEXT NOT NULL,
    acquired_at_utc     TEXT NOT NULL,
    expires_at_utc      TEXT NOT NULL,
    revoked_at_utc      TEXT,
    PRIMARY KEY (study_id, driver_term)
);

-- Atomic command idempotency receipts (committed in SAME transaction as events & outbox)
CREATE TABLE command_receipts (
    principal_id        TEXT NOT NULL,
    scope_id            TEXT NOT NULL,
    command_id          TEXT NOT NULL,
    request_digest      TEXT NOT NULL,
    http_status         INTEGER NOT NULL,
    response_json       TEXT NOT NULL,
    committed_seq       INTEGER NOT NULL,
    created_at_utc      TEXT NOT NULL,
    PRIMARY KEY (principal_id, scope_id, command_id)
);

-- Authoritative append-only event stream (events.jsonl is a deterministic export of this table)
CREATE TABLE journal_events (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT, -- BIGSERIAL / GENERATED ALWAYS AS IDENTITY in Postgres
    event_id            TEXT NOT NULL UNIQUE,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    study_id            TEXT REFERENCES studies(study_id),
    event_type          TEXT NOT NULL,
    schema_version      INTEGER NOT NULL,
    authority_class     TEXT NOT NULL CHECK (authority_class IN ('authority','extension')),
    actor_principal     TEXT NOT NULL,
    protocol_rev        INTEGER,
    payload_json        TEXT NOT NULL,
    visibility_class    TEXT NOT NULL DEFAULT 'normal' CHECK (visibility_class IN ('normal','embargoed','restricted')),
    created_at_utc      TEXT NOT NULL
);
CREATE INDEX idx_journal_study_seq ON journal_events(study_id, seq);
CREATE INDEX idx_journal_type_seq  ON journal_events(event_type, seq);

-- Dynamic Blade / Module Registry (Port 8 — ZERO hardcoded SQL CHECK on blade kinds!)
CREATE TABLE blade_kinds (
    kind_id             TEXT PRIMARY KEY,
    schema_ref          TEXT NOT NULL,
    schema_version      INTEGER NOT NULL,
    authority_capable   INTEGER NOT NULL DEFAULT 0 CHECK (authority_capable IN (0, 1))
);

CREATE TABLE blade_revisions (
    blade_id            TEXT NOT NULL,
    version             TEXT NOT NULL,
    kind_id             TEXT NOT NULL REFERENCES blade_kinds(kind_id),
    manifest_digest     TEXT NOT NULL UNIQUE,
    code_digest         TEXT NOT NULL,
    manifest_json       TEXT NOT NULL,
    lifecycle           TEXT NOT NULL CHECK (lifecycle IN ('shadow','advisory','blocking','retired')),
    selftest_passed     INTEGER NOT NULL DEFAULT 0 CHECK (selftest_passed IN (0, 1)),
    installed_by        TEXT NOT NULL,
    installed_at_utc    TEXT NOT NULL,
    PRIMARY KEY (blade_id, version)
);

CREATE TABLE blade_activations (
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    blade_id            TEXT NOT NULL,
    version             TEXT NOT NULL,
    enforcement         TEXT NOT NULL, -- off | async | advisory | blocking | blocking_if("...")
    updated_protocol_rev INTEGER NOT NULL,
    updated_at_utc      TEXT NOT NULL,
    PRIMARY KEY (study_id, blade_id),
    FOREIGN KEY (blade_id, version) REFERENCES blade_revisions(blade_id, version)
);

-- Cards, Experiments, Attempts, Stages
CREATE TABLE cards (
    card_id             TEXT PRIMARY KEY,
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    hypothesis_id       TEXT NOT NULL,
    card_rev            INTEGER NOT NULL DEFAULT 1,
    state               TEXT NOT NULL CHECK (state IN ('DRAFT','PREPARING','PREPARED','ADMITTED','CONSUMED','STALE','CANCELLED','SUPERSEDED')),
    depends_on_json     TEXT NOT NULL, -- parent_attempt_id, measurement_digest, admission_digest
    workspace_ref       TEXT,
    payload_blob_ref    TEXT NOT NULL,
    created_at_utc      TEXT NOT NULL,
    updated_at_utc      TEXT NOT NULL
);

CREATE TABLE experiments (
    experiment_id       TEXT PRIMARY KEY,
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    card_id             TEXT REFERENCES cards(card_id),
    arm_name            TEXT NOT NULL,
    control_exp_id      TEXT REFERENCES experiments(experiment_id),
    eval_contract_id    TEXT NOT NULL,
    eval_closure_sha256 TEXT NOT NULL,
    protocol_rev        INTEGER NOT NULL,
    inferential_tier    TEXT NOT NULL CHECK (inferential_tier IN ('EXPLORATORY','CONFIRMATORY_WAVE','FINAL_LOCKBOX')),
    wave_id             TEXT,
    created_at_utc      TEXT NOT NULL
);

CREATE TABLE attempts (
    attempt_id              TEXT PRIMARY KEY,
    experiment_id           TEXT NOT NULL REFERENCES experiments(experiment_id),
    study_id                TEXT NOT NULL REFERENCES studies(study_id),
    attempt_no              INTEGER NOT NULL,
    attempt_kind            TEXT NOT NULL CHECK (attempt_kind IN ('artifact','experiment','eval','adopted')),
    parent_attempt_id       TEXT REFERENCES attempts(attempt_id),
    source_digest           TEXT NOT NULL,
    applied_config_digest   TEXT NOT NULL,
    provenance_level        TEXT NOT NULL CHECK (provenance_level IN ('UNMANAGED_ADOPTED','WRAPPED_OBSERVED','STAGED_VERIFIED','ISOLATED_ATTESTED')),
    execution_outcome       TEXT NOT NULL CHECK (execution_outcome IN ('QUEUED','READY','STARTING','RUNNING','SUCCEEDED','FAILED','CRASHED','CANCELLED','UNKNOWN','REUSED')),
    measurement_validity    TEXT NOT NULL DEFAULT 'NOT_MEASURED' CHECK (measurement_validity IN ('NOT_MEASURED','UNVERIFIED_SELF_REPORTED','VALID_OBSERVED','VALID_PROTECTED','INVALIDATED')),
    implementation_status   TEXT NOT NULL DEFAULT 'NOT_CHECKED' CHECK (implementation_status IN ('NOT_CHECKED','CLEAN','INERT_PATH','DEFECTIVE_IMPL','LEAKAGE_DETECTED')),
    scientific_verdict      TEXT NOT NULL DEFAULT 'PENDING' CHECK (scientific_verdict IN ('PENDING','GO','KILL','INCONCLUSIVE','EXPLORATORY_ONLY','RETRACTED')),
    isolation_attest_json   TEXT NOT NULL,
    metrics_json            TEXT,
    created_at_utc          TEXT NOT NULL,
    updated_at_utc          TEXT NOT NULL,
    UNIQUE (experiment_id, attempt_no)
);

CREATE TABLE stage_runs (
    attempt_id          TEXT NOT NULL REFERENCES attempts(attempt_id),
    stage_id            TEXT NOT NULL,
    run_no              INTEGER NOT NULL DEFAULT 1,
    role                TEXT NOT NULL,
    cache_key           TEXT,
    reused_from_attempt TEXT REFERENCES attempts(attempt_id),
    invocation_key      TEXT NOT NULL UNIQUE,
    execution_fence     INTEGER NOT NULL,
    state               TEXT NOT NULL CHECK (state IN ('WAITING','READY','GRANTED','STARTING','RUNNING','SUCCEEDED','FAILED','CANCELLED','UNKNOWN','REUSED','SKIPPED','BLOCKED')),
    native_handle_json  TEXT, -- boot_id, pid, start_time, cgroup_id / slurm_job_id
    output_manifest_ref TEXT,
    checkpoint_ref      TEXT,
    started_at_utc      TEXT,
    finished_at_utc     TEXT,
    PRIMARY KEY (attempt_id, stage_id, run_no)
);

-- Resource Reservations, Budgets, Exposure / Lockbox, Guards & Obligations
CREATE TABLE resource_reservations (
    reservation_id      TEXT PRIMARY KEY,
    pool_id             TEXT NOT NULL,
    resource_id         TEXT NOT NULL, -- vendor-neutral: cpu:0-7, nvidia:GPU-UUID, rocm:0, tpu:v5e-0, slurm:part
    invocation_key      TEXT NOT NULL REFERENCES stage_runs(invocation_key),
    execution_fence     INTEGER NOT NULL,
    state               TEXT NOT NULL CHECK (state IN ('RESERVED','ACTIVE','UNKNOWN_HELD','RELEASED')),
    granted_at_utc      TEXT NOT NULL,
    released_at_utc     TEXT,
    release_proof_json  TEXT
);
CREATE UNIQUE INDEX idx_res_active_exclusive ON resource_reservations(pool_id, resource_id)
    WHERE state IN ('RESERVED','ACTIVE','UNKNOWN_HELD');

CREATE TABLE budget_accounts (
    budget_root_id      TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    device_hours_cap    REAL,
    usd_cap             REAL,
    device_hours_spent  REAL NOT NULL DEFAULT 0.0,
    usd_spent           REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE budget_entries (
    entry_id            TEXT PRIMARY KEY,
    budget_root_id      TEXT NOT NULL REFERENCES budget_accounts(budget_root_id),
    subject_id          TEXT NOT NULL,
    kind                TEXT NOT NULL CHECK (kind IN ('RESERVE','SETTLE','RELEASE_UNUSED')),
    device_hours        REAL NOT NULL DEFAULT 0.0,
    usd                 REAL NOT NULL DEFAULT 0.0,
    created_at_utc      TEXT NOT NULL
);

CREATE TABLE exposure_releases (
    release_id          TEXT PRIMARY KEY,
    content_sha256      TEXT NOT NULL UNIQUE,
    dataset_name        TEXT NOT NULL,
    alpha_wave_budget   REAL NOT NULL DEFAULT 0.025,
    alpha_lockbox_budget REAL NOT NULL DEFAULT 0.025,
    waves_consumed      INTEGER NOT NULL DEFAULT 0,
    lockbox_consumed    INTEGER NOT NULL DEFAULT 0,
    vault_high_water    TEXT NOT NULL
);

CREATE TABLE exposure_tickets (
    ticket_id           TEXT PRIMARY KEY,
    release_id          TEXT NOT NULL REFERENCES exposure_releases(release_id),
    study_id            TEXT NOT NULL REFERENCES studies(study_id),
    tier                TEXT NOT NULL CHECK (tier IN ('CONFIRMATORY_WAVE','FINAL_LOCKBOX')),
    wave_slot           INTEGER,
    alpha_allocated     REAL NOT NULL,
    state               TEXT NOT NULL CHECK (state IN ('MINTED','PRE_READ_BURNED','SCORED','OUTCOME_UNKNOWN','EMBARGOED')),
    manifest_digest     TEXT NOT NULL,
    burned_at_utc       TEXT,
    settled_at_utc      TEXT
);

CREATE TABLE authoritative_guards (
    guard_id            TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    domain_id           TEXT NOT NULL,
    scope_key           TEXT NOT NULL,
    guard_kind          TEXT NOT NULL CHECK (guard_kind IN ('EXACT_REPEAT_BLOCK','KILL_LIST_BAN','EMBARGO_HOLD','BLADE_BARRIER')),
    fingerprint         TEXT NOT NULL,
    strikes             INTEGER NOT NULL DEFAULT 1,
    active              INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    evidence_refs_json  TEXT NOT NULL,
    created_at_utc      TEXT NOT NULL
);
CREATE INDEX idx_guards_lookup ON authoritative_guards(namespace_id, domain_id, scope_key, active);

CREATE TABLE obligations (
    obligation_id       TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL REFERENCES namespaces(namespace_id),
    study_id            TEXT REFERENCES studies(study_id),
    kind                TEXT NOT NULL, -- open registry value (prepare_card, research_wave, publish, blade_run, ...)
    priority_class      TEXT NOT NULL CHECK (priority_class IN ('must','should','info')),
    state               TEXT NOT NULL CHECK (state IN ('PENDING','CLAIMED','RUNNING','RETRY_WAIT','NEEDS_BACKFILL','SATISFIED','FAILED','SUPERSEDED','CANCELLED')),
    claim_rev           INTEGER NOT NULL DEFAULT 0,
    holder_principal    TEXT,
    lease_expires_utc   TEXT,
    acceptance_mode     TEXT NOT NULL CHECK (acceptance_mode IN ('kernel_recompute','schema_readback','wave_manifest','human_approval','blade_receipt')),
    blocks_transition   TEXT, -- nullable: transition name if blocking
    input_digest        TEXT NOT NULL,
    context_json        TEXT NOT NULL,
    output_schema_ref   TEXT NOT NULL,
    receipt_json        TEXT,
    coalesce_key        TEXT,
    created_at_utc      TEXT NOT NULL,
    updated_at_utc      TEXT NOT NULL
);
CREATE INDEX idx_obligations_pending ON obligations(study_id, state, priority_class);

CREATE TABLE timer_occurrences (
    schedule_id         TEXT NOT NULL,
    scheduled_instant   TEXT NOT NULL,
    schedule_revision   INTEGER NOT NULL,
    obligation_id       TEXT REFERENCES obligations(obligation_id),
    fired_at_utc        TEXT NOT NULL,
    PRIMARY KEY (schedule_id, scheduled_instant, schedule_revision)
);
```

### 6.2 Unified Cross-Domain `knowledge.sqlite` (Global `Concept`, `Domain`, First-Class `Problem`, 2-Axis `Lesson`, Pre-Retrieval ACLs)

**Core Design Rules:**
1. **Namespace-Global Identity:** Primary key is `(namespace_id, entity_id)` — **never** `(study_id, id)`. Study and domain memberships live in join tables (`study_memberships`, `domain_memberships`), so one query on `hard_negative_mining` returns authorized observations across `recsys`, `embeddings`, and `search` grouped by `(domain, task_family, data_regime, implementation, fidelity, endpoint, control, inferential_tier, evidence_validity)` — **never pooling incompatible metric scales into one fake global number**.
2. **Dynamic Registries with Foreign Keys:** `entity_types`, `edge_types`, and `edge_type_pairs` replace all `v5.3` hardcoded SQL `CHECK` constraints.
3. **Three Distinct Graph Acyclicity Rules:** (a) Evidence dependency DAG — no self-support; (b) Execution dependency DAG — no circular stage prerequisites; (c) Semantic graph — cycles ALLOWED where meaningful (`Problem --raises--> Question --investigates--> Problem`).
4. **Pre-Retrieval ACL Enforcement:** Every FTS5 query, Memora cue lookup, count, facet, snippet, and neighbor expansion joins `acl_grants` **BEFORE** candidate generation so private titles/aliases/existence never leak. Derived caches (embeddings, Memora abstractions) carry `(content_digest, abstractor_ver, model_id, acl_policy_id)` and invalidate on revocation.
5. **Monotonic Watermark:** `projection_watermarks` rejects backwards watermark movement and stores the authority event `seq` that each projection reflects.

```sql
-- ============================================================================
-- LOOPLAB 2.0 CROSS-DOMAIN KNOWLEDGE STORE DDL (SQLite + FTS5 + Memora)
-- ============================================================================

CREATE TABLE projection_watermarks (
    namespace_id        TEXT PRIMARY KEY,
    last_authority_seq  INTEGER NOT NULL,
    updated_at_utc      TEXT NOT NULL
);

CREATE TABLE domains (
    domain_id           TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL,
    name                TEXT NOT NULL,
    description         TEXT NOT NULL DEFAULT '',
    UNIQUE (namespace_id, name)
);

CREATE TABLE entity_types (
    type_id             TEXT PRIMARY KEY, -- Concept, Problem, Question, Hypothesis, Experiment, Evidence, Lesson, Skill, ...
    schema_ref          TEXT NOT NULL,
    schema_version      INTEGER NOT NULL
);

CREATE TABLE entities (
    namespace_id        TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    type_id             TEXT NOT NULL REFERENCES entity_types(type_id),
    current_rev         INTEGER NOT NULL DEFAULT 1,
    acl_policy_id       TEXT NOT NULL,
    canonical_title     TEXT NOT NULL,
    summary_text        TEXT NOT NULL DEFAULT '',
    created_event_seq   INTEGER NOT NULL,
    updated_event_seq   INTEGER NOT NULL,
    PRIMARY KEY (namespace_id, entity_id)
);

CREATE TABLE entity_revisions (
    namespace_id        TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    rev                 INTEGER NOT NULL,
    payload_json        TEXT NOT NULL,
    source_event_seq    INTEGER NOT NULL,
    validity            TEXT NOT NULL CHECK (validity IN ('ACTIVE','SUPERSEDED','RETRACTED','INVALIDATED')),
    PRIMARY KEY (namespace_id, entity_id, rev),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);

CREATE TABLE study_memberships (
    namespace_id        TEXT NOT NULL,
    study_id            TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    role                TEXT NOT NULL,
    PRIMARY KEY (namespace_id, study_id, entity_id, role),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);

CREATE TABLE domain_memberships (
    namespace_id        TEXT NOT NULL,
    domain_id           TEXT NOT NULL REFERENCES domains(domain_id),
    entity_id           TEXT NOT NULL,
    role                TEXT NOT NULL DEFAULT 'primary',
    PRIMARY KEY (namespace_id, domain_id, entity_id),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);

-- First-Class Global Concepts & Multilingual Aliases
CREATE TABLE concept_aliases (
    namespace_id        TEXT NOT NULL,
    concept_id          TEXT NOT NULL,
    alias_text          TEXT NOT NULL,
    language            TEXT NOT NULL DEFAULT 'en',
    scope_ref           TEXT NOT NULL DEFAULT '*',
    validity            TEXT NOT NULL DEFAULT 'ACTIVE',
    PRIMARY KEY (namespace_id, concept_id, alias_text, language),
    FOREIGN KEY (namespace_id, concept_id) REFERENCES entities(namespace_id, entity_id)
);

-- First-Class Problem Pattern + Scoped Problem Occurrences
CREATE TABLE problems (
    namespace_id        TEXT NOT NULL,
    problem_id          TEXT NOT NULL,
    severity            TEXT NOT NULL CHECK (severity IN ('low','medium','high','critical')),
    state               TEXT NOT NULL CHECK (state IN ('SUSPECTED','PROVEN','PARTIALLY_MITIGATED','RESOLVED','DISMISSED','RETRACTED','REOPENED')),
    resolution_criteria TEXT NOT NULL,
    PRIMARY KEY (namespace_id, problem_id),
    FOREIGN KEY (namespace_id, problem_id) REFERENCES entities(namespace_id, entity_id)
);

CREATE TABLE problem_occurrences (
    occurrence_id       TEXT PRIMARY KEY,
    namespace_id        TEXT NOT NULL,
    problem_id          TEXT NOT NULL,
    study_id            TEXT NOT NULL,
    domain_id           TEXT NOT NULL REFERENCES domains(domain_id),
    attempt_id          TEXT,
    evidence_ref        TEXT,
    state               TEXT NOT NULL CHECK (state IN ('SUSPECTED','PROVEN','PARTIALLY_MITIGATED','RESOLVED','RETRACTED')),
    FOREIGN KEY (namespace_id, problem_id) REFERENCES problems(namespace_id, problem_id)
);

-- 2-Axis Lessons (direction vs implementation — REFUTED_DESIGN_INSTANCE never poisons good directions!)
CREATE TABLE lessons (
    namespace_id            TEXT NOT NULL,
    lesson_id               TEXT NOT NULL,
    direction_assessment    TEXT NOT NULL CHECK (direction_assessment IN ('SUPPORTED','REFUTED','INCONCLUSIVE','UNTESTED_DUE_TO_IMPL')),
    implementation_status   TEXT NOT NULL CHECK (implementation_status IN ('VALID_IMPL','REFUTED_DESIGN_INSTANCE','INERT_PATH','LEAKY_IMPL')),
    applicability_scope     TEXT NOT NULL, -- JSON: domain, data_regime, scale
    evidence_refs_json      TEXT NOT NULL,
    PRIMARY KEY (namespace_id, lesson_id),
    FOREIGN KEY (namespace_id, lesson_id) REFERENCES entities(namespace_id, entity_id)
);

-- Dynamic Edge Registry + Typed Edges + Evidence Binding
CREATE TABLE edge_types (
    edge_type_id        TEXT PRIMARY KEY, -- raises, investigates, establishes, tests_mitigation_for, supports_resolution_of, instantiates_concept, ...
    schema_ref          TEXT NOT NULL,
    symmetry            TEXT NOT NULL CHECK (symmetry IN ('directed','symmetric')),
    cycle_policy        TEXT NOT NULL CHECK (cycle_policy IN ('dag_strict','semantic_allowed'))
);

CREATE TABLE edge_type_pairs (
    edge_type_id        TEXT NOT NULL REFERENCES edge_types(edge_type_id),
    source_type         TEXT NOT NULL REFERENCES entity_types(type_id),
    target_type         TEXT NOT NULL REFERENCES entity_types(type_id),
    PRIMARY KEY (edge_type_id, source_type, target_type)
);

CREATE TABLE edges (
    namespace_id        TEXT NOT NULL,
    edge_id             TEXT NOT NULL,
    edge_type_id        TEXT NOT NULL REFERENCES edge_types(edge_type_id),
    source_id           TEXT NOT NULL,
    source_rev          INTEGER NOT NULL,
    target_id           TEXT NOT NULL,
    target_rev          INTEGER NOT NULL,
    assertion_json      TEXT NOT NULL,
    validity            TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (validity IN ('ACTIVE','RETRACTED','SUPERSEDED')),
    PRIMARY KEY (namespace_id, edge_id),
    FOREIGN KEY (namespace_id, source_id) REFERENCES entities(namespace_id, entity_id),
    FOREIGN KEY (namespace_id, target_id) REFERENCES entities(namespace_id, entity_id)
);
CREATE INDEX idx_edges_fwd ON edges(namespace_id, source_id, edge_type_id, validity);
CREATE INDEX idx_edges_rev ON edges(namespace_id, target_id, edge_type_id, validity);

CREATE TABLE edge_evidence (
    namespace_id        TEXT NOT NULL,
    edge_id             TEXT NOT NULL,
    evidence_entity_id  TEXT NOT NULL,
    evidence_rev        INTEGER NOT NULL,
    PRIMARY KEY (namespace_id, edge_id, evidence_entity_id, evidence_rev),
    FOREIGN KEY (namespace_id, edge_id) REFERENCES edges(namespace_id, edge_id)
);

-- Pre-retrieval ACLs + Unicode FTS5 + Memora Derived Abstractions + External KB Sync
CREATE TABLE acl_grants (
    acl_policy_id       TEXT NOT NULL,
    principal_pattern   TEXT NOT NULL,
    permission          TEXT NOT NULL CHECK (permission IN ('read','write','sync')),
    PRIMARY KEY (acl_policy_id, principal_pattern, permission)
);

CREATE VIRTUAL TABLE entities_fts USING fts5(
    namespace_id UNINDEXED,
    entity_id UNINDEXED,
    acl_policy_id UNINDEXED,
    title,
    body,
    memora_cues,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TABLE external_sync_links (
    connector_id        TEXT NOT NULL, -- obsidian, confluence_kb, wiki_git, neo4j
    remote_id           TEXT NOT NULL,
    namespace_id        TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    remote_version      TEXT NOT NULL,
    base_digest         TEXT NOT NULL,
    sync_state          TEXT NOT NULL CHECK (sync_state IN ('SYNCED','LOCAL_DIRTY','REMOTE_DIRTY','CONFLICT')),
    updated_at_utc      TEXT NOT NULL,
    PRIMARY KEY (connector_id, remote_id),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);
```

### 6.3 `ArtifactStore` (`BinaryCAS` + Parquet `per_query` + S3/NFS)

- **Content-Addressed Blobs (`BinaryCAS`):** Stored at `cas/sha256/<ab>/<digest>` with atomic write-temp-fsync-rename. Materialization into candidate workspaces uses **read-only private projections** (copy or read-only reflink/hardlink inside a non-writable subtree, never trusting writable hardlinks — preserving `core/binary_cas.py` safety).
- **Parquet `per_query` Schema (replacing ad-hoc NPZ/JSONL):** Every scorer emits a canonical Arrow/Parquet table pinned by `manifest.json` (`release_id`, `scorer_closure_sha256`, `attempt_id`, `row_count`, `schema_hash`):
  - Columns: `query_id: string` (deduplicated key), `cluster_id: string` (for cluster bootstrap), `cohort: string` (slice/family), `weight: float64`, `eligible: bool`, `metric_name: string`, `value: float64`, `baseline_value: float64?`.
  - Preserves v1 `harness/per_query.py` row-alignment, duplicate-key refusal, and missing-slice fail-closed checks.

---

## 7. Event-Driven + Cron Blade/Module Engine & Director Anti-Chaos Governance

LoopLab 2.0 **destroys the rigid 5-station waterfall**. Every scientific check, cognitive worker, knowledge updater, and publisher is a **Blade** declared by a unified manifest and bound to events, schedules, and optional state-machine transitions.

### 7.1 Unified Blade Manifest Schema (`looplab.blade/v1`)

```yaml
api_version: looplab.blade/v1
id: trust.temporal-leakage
version: 1.3.0
kind: validator                     # FK into blade_kinds (validator | cognition | projector | publisher | hook)
authority_tier: authority           # authority (owner-installed outside workspace) | non_authority (out-of-process)
implementation:
  adapter: python-worker            # python-pure | out-of-process-worker | external-harness
  entry: temporal_checks:run
  digest: sha256:9d4f...

on:
  events: [attempt.snapshot_frozen, data.release_changed]
  cron: null                        # 5-field cron (or null); fired by thin clock adapter into timer_occurrences
  every_s: null                     # bounded interval >= 15s
  every_nodes: null                 # cadence_due window (resilient to k>1 fan-out)
  manual: true

scope:
  domains: ["*"]
  subjects: [attempt]

blocks: [accelerator_lease_grant]   # [] = pure parallel background; or named transition barriers
enforcement: 'blocking_if("estimated_device_hours >= 2.0 and isolation_tier != \"L0\"")'

depends_on:
  - blade: provenance.snapshot
    require: current                # verified against current input_digest + protocol_rev

inputs:
  schema: schemas/temporal_input_v1.json
  bindings: [source_digest, applied_config_digest, data_release, protocol_rev]

outputs:
  schema: schemas/temporal_result_v1.json

origin:
  type: incident                    # incident | user_request | research_paper | rsi_proposal
  ref: "issue:temporal-join-regression-2026-11"

selftest:
  positive:
    - fixture: fixtures/future_label_join.json
      expected: fail
  negative:
    - fixture: fixtures/causal_window_join.json
      expected: pass

timeout: { execution_s: 20, total_s: 60 }
budget:  { cpu_s: 30, memory_mib: 256, llm_usd: 0.0 }
fallback: { action: hold_transition, reason: verification_unavailable } # hold_transition | degrade_advisory | skip_recorded
delivery: { concurrency: 4, max_attempts: 3, coalesce_by: [subject_id, input_digest, version] }
lifecycle: advisory                 # shadow | advisory | blocking | retired
```

### 7.2 Safe AST `blocking_if` Expression Grammar (ZERO `eval()`)

Compiled once at manifest load via Python `ast.parse(..., mode="eval")` against a strict closed AST node whitelist (`Expression`, `BoolOp`, `UnaryOp(Not)`, `Compare`, `Name`, `Constant`, `List`/`Tuple` of constants). Attribute access (`obj.attr`), subscripts, calls, lambdas, comprehensions, and unknown identifiers are **hard-rejected at registration time (`400 INVALID_REQUEST`)**:

```ebnf
expr        := or_expr
or_expr     := and_expr ( "or" and_expr )*
and_expr    := not_expr ( "and" not_expr )*
not_expr    := [ "not" ] comparison
comparison  := atom [ ( "==" | "!=" | "<" | "<=" | ">" | ">=" | "in" | "not in" ) atom ]
atom        := allowed_ident | number | boolean | string | literal_list | "(" expr ")"
allowed_ident := "estimated_device_hours" | "estimated_usd" | "accelerator_count"
               | "isolation_tier" | "inferential_tier" | "provenance_level"
               | "attempt_kind" | "domain" | "preset" | "is_lockbox" | "stage_role"
```

### 7.3 Cycle, Event-Storm & Deadlock Prevention

1. **Static Cycle Rejection:** On `install`/`activate`, the kernel builds the `(event -> blade -> emitted_event)` and `depends_on` graph; any cycle among blocking blades or unbounded `event → event` self-triggers is rejected fail-closed.
2. **Runtime Recursion & Storm Caps:** Every event carries `causation_id`, `correlation_id`, and `hop_depth` (hard cap `max_hop_depth = 8`). Delivery uses `coalesce_by` + per-blade token-bucket rate limits + circuit breaker (3 consecutive infrastructure timeouts → `NEEDS_BACKFILL` + fallback policy).
3. **Zero-Latency Guarantee for `classic-ml-fast` vs Strict `heavy-gpu-ddp`:**
   - Preset `classic-ml-fast`: ALL cognitive/trust blades have `blocks: []` or `enforcement: async` (or `blocking_if("estimated_device_hours >= 1.0")`). Pre-run blocking gate latency = **0 ms**; graph updates, lessons, novelty, and leakage scans stream asynchronously in background while CPU training runs.
   - Preset `heavy-gpu-ddp`: deterministic CPU pre-GPU blades (`temporal-leakage`, `feature-nonempty`, `kill-list-exact`, `budget-cap`) set `blocks: [accelerator_lease_grant]`, `enforcement: blocking`; expensive LLM preflight/deep-research blades run in parallel with `prefetch_depth` or on `every_nodes: 5`.
4. **Flexible Publish & Parallel Knowledge Timing:**
   - `graph`, `lessons`, and `analysis` blades subscribe to `attempt.settled` / `evidence.committed` with `blocks: []` — building the Knowledge Graph continuously in parallel.
   - `publish` blades can bind to **`study.started`** (pre-run experiment design doc), **`every_nodes: 5`** (mid-run live status draft), AND **`study.completed`** (final report) — each with its own `human_approval` policy.

### 7.4 Director Anti-Chaos Governance (`ll pipeline`) & Controlled RSI Lifecycle

One unified command (`ll pipeline` + dedicated UI tab) groups ALL active blades into **3 clean shelves**:
1. **Shelf 1 — Blocking Gates** (can hold a transition; shows exact `blocks`, `blocking_if` expr, p95 latency ms, true catches / false alarms over 30d).
2. **Shelf 2 — Advisory** (emits warnings/badges/proposals without blocking; shows acceptance rate & cost).
3. **Shelf 3 — Parallel Background & Cron** (`blocks: []`: graph, lessons, MLflow sink, deep-research waves, scheduled sync).

Every shelf row displays `id@version`, `on`, `blocks`, `enforcement`, `origin` (incident/request link), 30-day utility telemetry (`caught`, `false_alarms`, `p95_ms`, `usd`), and 1-command/1-click toggle (`ll pipeline set <blade_id> off|async|advisory|blocking`).

**Controlled Self-Improvement (RSI) Lifecycle:**
```text
Proposal (from incident / hacker-fixer / Director)
  ──▶ selftest (positive + negative) + shadow replay on historical corpus
  ──▶ shadow (0 effect, telemetry logged)
  ──▶ advisory (human/agent visible, precision measured against held-back JudgeBench fixtures)
  ──▶ blocking (owner explicit promotion + canary rollout)
  ──▶ retired (auto-proposed by Director when 30d caught==0 or false_alarm_rate > threshold; past receipts preserved)
```

---

## 8. Dual-Contour Security, Trust Boundaries & Protected Statistical Inference

### 8.1 Contour 1: Interactive `operator_agent` ("User's Hands") — NEVER Blocked

- Authenticated via peer-authenticated local Unix socket / owner session credential (never inferred from a JSON role string or HTTP header).
- The `owner` can submit a protocol amendment, switch presets (`classic-ml-fast` or `heavy-gpu-ddp`), configure blades and take over a stale driver. A new scorer contract is pinned to the next revision.
- **Authority to Amend vs Authority to Attest:** Every owner mutation commits an audit event and advances `protocol_rev++` (`measurement_digest` vs `admission_digest` tracked separately). Historical attempts keep their original pinned contract; if an owner manually inspects sealed Lockbox labels, the exposure is recorded and the `fresh_blind_holdout` claim is withdrawn automatically — preserving scientific honesty without ever handcuffing the user.

### 8.2 Contour 2: Isolated Worker Sandbox (`ll run --isolated`) — Capability Vector

Isolation is attested as an **explicit capability vector** (`label_confidentiality`, `scorer_integrity`, `journal_integrity`, `process_containment`, `device_exclusivity`, `network_containment`, `credential_isolation`, `durability`) — never a misleading single scalar. `--isolated` **refuses launch (`412 ISOLATION_UNENFORCEABLE`)** if any required capability cannot be physically enforced on the host.

| Profile | Enforced Physical Boundary | Honest Claim & Trust Limit |
|---|---|---|
| **`L0`** | Local cooperative CPU, open data, zero setup friction | Exploratory provenance & reproducibility; no adversary defense. |
| **`L1`** | Same-UID supervised execution (`lease_supervisor`, CAS, optional Linux Landlock defense-in-depth) | Protects against accidental writes & leaks; same-UID unrestricted sibling processes remain inside TCB. |
| **`L1-Sealed`** | Protected holdout ciphertext encrypted with **`age`/X25519** to an external/operator recipient whose private key is **absent** from the training host | Protects sealed labels at rest on shared/notebook hosts; execution & device isolation stay at `L1`. |
| **`L2-Host`** | Separate OS principals (`looplab-authority`, `looplab-judge`, `looplab-worker`), immutable read-only scorer/authority paths, cgroup v2 device/process custody, restricted mounts & egress | Strong host-level Judge ≠ Player separation; host root/kernel remains in TCB. |
| **`L2-Container`** | Unprivileged container/user-namespace isolation, immutable scorer image digest, verified mounts & device allowlists, egress deny/allowlist, zero host Docker socket | Reproducible isolated workload; shared host kernel/driver TCB (use VM/dedicated node if insufficient). |
| **`L2-Blind-Vault`** | Training host (e.g. JupyterHub) sees only allowed features `X` and emits bounded **data-only Parquet predictions**; remote vault service holds `y`, ticket ledger, and signing key over **mTLS + short-lived workload credentials + nonce replay protection** | Full label secrecy & tamper-proof judge even in unprivileged JupyterHub; judge **never** imports candidate code or unpickles model objects. Local device exclusivity reported separately. |

**Untouched User Git Hygiene (`ADR-14`):** User repository `.git` (index, refs, hooks, config, working tree) is strictly read-only. Managed runs materialize immutable snapshots into private LoopLab-owned directories (`.looplab/worktrees/` or CAS trees). Promoting winning code back to the user repo uses a reviewed patch or Git bundle.

### 8.3 Protected Statistical Inference (`SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT`)

1. **Exploratory Tier:** Open validation set; paired/cluster bootstrap, CV stability, power/MDE & TOST (`looplab/packs/trust/stats.py`) guide search; explicitly stamped `EXPLORATORY_ONLY` (never claims prospective FWER).
2. **Confirmatory Waves (`α = 0.025`):** Five embargoed waves spending **`0.011 + 0.004 + 0.004 + 0.003 + 0.003 = 0.025`** over pre-registered arms on a physical `DatasetRelease` (`looplab/packs/trust/alpha_spending.py` + `looplab/adapters/isolation/protected_vault.py`):
   - **Strict Embargo (Dwork et al. + Side-Channel Suppression):** While a wave is open, all sealed scores, booleans, error subtypes, early completion timings, spend deltas, and graph consequences are withheld until all wave slots settle or are invalidated.
   - Conditional validity requires respecting the declared family and release-level overlap checks across renames/subsets/copies.
3. **Final One-Shot Lockbox (`α = 0.025`):** Fresh physical `DatasetRelease` verified disjoint from dev/wave splits; **pre-read ticket burn** (`PRE_READ_BURNED`) is durably committed at the `0600`-enforced vault authority *before* plaintext labels are read. Retracting/invalidating evidence NEVER refunds spent alpha or consumed Lockbox tickets.

---

## 9. Optional research modules and thin web UI

LoopLab 1.0's proven innovations are unpacked from the monolith into **five composable, optional Module Packs** (plus `judgebench`) — fixing every verified v1 defect along the way and distinguishing **operational blades** from **offline diagnostic instruments**.

### 9.1 Built-in module packs

*(Note: Column 2 lists historical v1 donor paths for provenance; Column 3 names the shipped LoopLab 2.0 modules under `looplab/`.)*

| Pack | Historical Donor v1 Paths | Shipped v2 Modules & Role | Mandatory v1 Fixes Enforced in v2 |
|---|---|---|---|
| **`pack:memory`** | *(v1)* `tools/memora.py`, `search/hybrid_merge.py`, `engine/memory.py`, `trust/lesson_guard.py`, `events/belief_*.py` | `looplab/packs/memory/{memora,hybrid_merge,lessons,auto_skills,belief}.py`: derived abstraction & cue indexing, hybrid lexical/vector retrieval, 2-axis lessons (`REFUTED_DESIGN_INSTANCE`), evidence-bound `SKILL.md` drafts | Replace ASCII `[a-z0-9]+` tokenizer with Unicode FTS5; include `(content_digest, model_id, acl_policy_id)` in Memora cache key; preserve null/tie results in `select_comparison_pairs`; keep `lesson_guard` advisory until JudgeBench-calibrated; keep `belief_key_split` as diagnostic instrument. |
| **`pack:novelty`** | *(v1)* `search/graded_novelty.py`, `search/novelty_recall.py`, `search/lock_in.py`, `search/archive.py`, `search/concept_*.py` | `looplab/packs/novelty/{graded_novelty,lock_in,qd_archive,concept_analytics}.py`: cross-domain novelty grading, anti-collapse lock-in detection, QD niche archive, observational concept-effect analytics | **Fix `grade_novelty` shortcut:** check `(code_closure_digest, applied_config_digest)` BEFORE param dict equality; split `DiversityArchive` into audit view vs certified breeding pool (exclude trust-flagged nodes from breeding); never call matched concept contrasts causal. |
| **`pack:preflight`** | *(v1)* `search/foresight.py`, `engine/activation.py`, `search/surrogate.py`, `engine/asha_monitor.py`, `engine/ablation.py` | `looplab/packs/preflight/{foresight,activation,surrogate,early_stop,ablation}.py`: predict-before-execute ranking, code-path activation & sensitivity probes, cheap surrogate, early-stop loss/ASHA monitors, ablation drivers | Separate receipts for predicted winner vs pilot winner vs protected full-fidelity winner; require matched sensitivity control alongside `activation.py` markers; preserve conservative polarity on candidate-reported `loss_trajectory`. |
| **`pack:trust`** | *(v1)* `trust/{harden,leakage,paired,decision_power,verifier_routing}.py`, `core/lockbox.py`, `runtime/{landlock,seccomp,lease_supervisor}.py`, `judgebench/` | `looplab/packs/trust/{harden,leakage,stats,alpha_spending,verifier_routing,judgebench}.py`, `looplab/adapters/isolation/{profiles,backends,protected_vault,blind_vault}.py`, `looplab/adapters/compute/local_process.py`: hardening, leakage/drift/reward-hack blades, stats kit, 5-wave alpha spending + vault, JudgeBench | **Fix `route_after_verification(None)` bug:** strictly separate `NOT_RUN`, `PARTIAL`, `ABSTAINED`, `FAILED`, `CLEAN`; require actual exploit execution in `harden.py` (not regex-only); distinguish accuracy vs agreement in `judgebench.py` to gate blade promotion (`shadow → advisory → blocking`). |
| **`pack:upstream`** | *(v1)* `engine/upstream_*.py`, `engine/code_*.py`, `harness/{checkpoints,attempt_import}.py` | `looplab/packs/upstream/{checkpoints,promotion}.py` + `looplab/runtime/bash_reconcile.py`: safe promotion of winning code into next study base, cooperative mid-run checkpoints, honest external import | Decouple completely from legacy Engine mixins; keep user `.git` read-only (export explicit patch/bundle); unify `attempt_import` into single `AuthorityStore` with `UNMANAGED_ADOPTED` provenance. |

### 9.2 Cross-Pack Synergy Dataflow (Whole > Sum of Parts)

```mermaid
flowchart LR
    EV["Authority Journal Events"] --> MEM["pack:memory (Memora + CASE + 2-Axis Lessons)"]
    EV --> NOV["pack:novelty (Global Concepts + Lock-In + QD Archive)"]
    EV --> PRE["pack:preflight (Foresight + Surrogate + Activation + ASHA)"]
    EV --> TRU["pack:trust (Leakage + Harden + Stats + Alpha/Lockbox)"]
    EV --> UPS["pack:upstream (Checkpoints + Base Promotion)"]

    MEM <--> KG["Global Cross-Domain KnowledgeStore (Concept + Problem + Lesson + Skill)"]
    NOV <--> KG
    TRU -- "proven bugs & exploits -> Problem + selftest" --> KG
    KG -- "CASE + Proven Problems + Kill-List" --> PRE
    KG -- "Global Concepts + Memora Cues" --> NOV
    NOV -- "Lock-in alert -> research_wave Obligation" --> EV
    TRU -- "judgebench calibrates blade precision" --> EV
    UPS -- "base promoted -> selective Card STALE" --> EV
```

- **Synergy Loop 1 (Zero-Duplicate Exploration at 1,000+ Exps):** `pack:novelty` combines exact code/config digests + global `Concept` neighbors + `pack:memory` Memora cues + QD archive coverage; when `lock_in` detects niche collapse, it emits a `research_wave` obligation (`6 Codex + 6 Kimi`).
- **Synergy Loop 2 (Implementation Bugs Never Poison Good Ideas):** When `pack:preflight` (`activation` / `critic`) or `pack:trust` (`leakage` / `reward_hack`) flags a broken implementation, `pack:memory` logs `REFUTED_DESIGN_INSTANCE` + opens a first-class `Problem` node (without adding a direction strike to `Kill-List`), feeding future `foresight` predictions.
- **Synergy Loop 3 (Self-Hardening Verifiers):** `pack:trust` (`harden` hacker–fixer–solver) converts reproduced exploits into `Problem` nodes and positive/negative `selftest` fixtures; `judgebench` evaluates every proposed RSI blade on held-back fixtures before the Director promotes `shadow → advisory → blocking`.

### 9.3 Thin 3-Screen Built-In UI (`looplab/web/`)

The UI exposes three screens and two drawers.
1. **Screen 1 — `Overview / Graph / Attempt`:** Live study meter, Banded Grid-Pack + Auto-Collapse graph  that collapses `artifact → N×fit → multi-view eval` clusters across studies, orthogonal result badges, and single-click diff/logs/Parquet cohort breakdown.
2. **Screen 2 — `Pipeline` (3-Shelf Director View):** *Blocking Gates* / *Advisory* / *Parallel Background & Cron* shelves showing `on`, `blocks`, `enforcement`, `origin`, 30-day utility telemetry (`caught`, `false_alarms`, `p95_ms`, `usd`), and 1-click toggle/reconfigure.
3. **Screen 3 — `Approvals & Knowledge`:** Pending `human_approval` obligations (Confluence multi-page preview with exact `space + title/pageId` before Approve, Lockbox reveal approval, RSI blade promotion approval) + Global `Problem` / `Concept` / `Kill-List` explorer.

---

## 10. Exact `looplab/` Package Layout & 10-Worker Parallel Build Plan

### 10.1 Root package layout

LoopLab 2.0 ships as the root `looplab/` Python package. Both `looplab` and
`ll` resolve to `looplab.clients.cli:main`. Acceptance tests live in `tests/`.

**Programmatic Zero-LLM Kernel Gate (`tests/test_kernel_purity.py`):**
- Walks every `.py` file under `looplab/protocol/` and `looplab/core/` with `ast.walk()` (catching **top-level, conditional, AND function-local** `import` / `ImportFrom` statements!).
- Hard-forbids importing `openai`, `anthropic`, `httpx`, `fastapi`, `uvicorn`, `numpy`, `pyarrow`, `sqlalchemy`, `psycopg`, `mlflow`, `looplab.adapters`, `looplab.packs`, `looplab.workers`, or `looplab.web`.
- Verified in CI inside a clean stdlib-only virtualenv.

```text
looplab/
├── protocol/                       # [Lane 1] Canonical schemas, immutable DTOs, error codes, OpenAPI/MCP schema gen
│   ├── __init__.py
│   ├── dto.py                      # Closed versioned dataclasses (Study, ProtocolRevision, Obligation, TaskEnvelope, ...)
│   ├── commands.py                 # Canonical 4+2 verb schemas & discriminated payloads
│   ├── errors.py                   # Typed error taxonomy (400..503)
│   └── schema_gen.py               # Generates JSON Schema / OpenAPI / stdlib MCP tool definitions
├── core/                           # [Lane 1] LLM-free deterministic microkernel (stdlib + protocol ONLY!)
│   ├── __init__.py
│   ├── ports.py                    # Canonical 8-Port Python Protocol SPI
│   ├── state_machine.py            # Pure reducers & legal transitions (Study, Card, Attempt, StageRun, Obligation, Problem)
│   ├── leases.py                   # protocol_rev, driver_term, claim_rev, execution_fence & restore fencing
│   ├── policy.py                   # Safe AST blocking_if evaluator (0 eval!), guard matching, presets
│   ├── meter.py                    # <= 2,048 UTF-8 byte FreeHand Scientific & Resource Meter projector
│   └── service.py                  # Transactional command coordinator (start, submit, ack, finish, status, next/wait)
├── adapters/
│   ├── authority/                  # [Lane 2] Port 1: AuthorityStore implementations & migrations
│   │   ├── sqlite_store.py         # SQLite >= 3.45 WAL + synchronous=FULL + Zero-FUSE probe + backup
│   │   ├── postgres_store.py       # PostgreSQL parity (row locks / SERIALIZABLE + retry)
│   │   └── migrations.py           # Versioned expand/backfill/verify/switch DDL runner
│   ├── artifacts/                  # [Lane 3] Port 3: ArtifactStore
│   │   ├── local_cas.py            # SHA-256 BinaryCAS + private read-only materialization
│   │   ├── parquet_store.py        # Per-query Parquet writer/reader + row alignment validator
│   │   └── remote_stubs.py         # S3/NFS reference adapter + contract hooks
│   ├── compute/                    # [Lane 4] Port 4: ComputeBackend + ResourceAllocator (0 CUDA in kernel!)
│   │   ├── allocator.py            # Generalized ResourceSpec gang allocator + aging anti-starvation
│   │   ├── local_process.py        # Process-tree supervisor (subreaper/cgroup/Job Object) + UNKNOWN reconciliation
│   │   ├── accelerators.py         # Pluggable inventory providers (CPU, NVIDIA, ROCm, TPU, simulator)
│   │   └── cluster_adapters.py     # Slurm / Kubernetes / Ray / SSH reference compute adapters
│   ├── isolation/                  # [Lane 5] Port 5: IsolationProvider + Protected Judge
│   │   ├── profiles.py             # L0, L1, L1-Sealed (age/X25519), L2-Host, L2-Container capability prober
│   │   ├── backends.py             # Concrete local L0/L1 boundary backends
│   │   ├── protected_vault.py      # 0600-enforced ProtectedVault + AlphaSpendingLedger statistical ticket ledger
│   │   ├── blind_vault.py          # L2-Blind-Vault mTLS client/server + data-only prediction judge + pre-read burn
│   │   └── owner_auth.py           # Peer-authenticated owner channel vs scoped worker capability tokens
│   ├── knowledge/                  # [Lane 6] Port 2: KnowledgeStore + KnowledgeSync
│   │   ├── sqlite_kg.py            # Cross-domain KG + dynamic entity/edge registries + Problem + Unicode FTS5 + pre-ACL
│   │   └── sync_connectors.py      # Bidirectional Markdown/Obsidian & Confluence-KB reference sync + conflict tracking
│   ├── agents/                     # [Lane 8] Port 6: AgentBackend + WaveExecutor
│   │   ├── exec_backend.py         # Open YAML/plugin CLI runner + durable PID/session post-restart custody
│   │   └── worker_pool.py          # Optional unprivileged looplab-worker-pool (6+6 semaphores, RAM guard, durable waves)
│   └── delivery/                   # [Lane 9] Port 7: EventSink + Publisher
│       ├── mlflow_sink.py          # Out-of-process live tailer -> MLflow
│       ├── outbox_publisher.py     # Optimistic version-checked PublicationOutbox + write_intent + readback verifier
│       └── confluence_plugin.py    # Confluence Cloud REST v2 publisher (human_approval -> causal marker -> readback)
├── runtime/                        # [Lane 3] FreeHand Bash, Stage DAG, Acceptance, Supervisor & Git Hygiene
│   ├── acceptance.py               # Stdlib JSON Schema validator, CAS SchemaReadbackVerifier & WaveManifestVerifier
│   ├── stage_dag.py                # Declarative prep->train->eval->post DAG + hermetic content-addressed cache + resume
│   ├── managed_stage.py            # Private CAS workspace materialization & open/protected stage settlement
│   ├── paired_comparison.py        # Automatic paired Parquet comparison consumer
│   ├── supervisor.py               # Background consumer for projections, blades, timers, stages, and publications
│   ├── bash_reconcile.py           # ll wrap, ll adopt <dir|pid>, drop-folder observer, scoped env helpers
│   └── workspace.py                # Private worktrees/snapshots keeping user .git untouched (ADR-14)
├── blades/                         # [Lane 7] Port 8: Event-Driven + Cron Blade Engine & Director Governance
│   ├── registry.py                 # Dynamic DB-backed BladeRegistry + safe YAML parser + plugin discovery (entry_points)
│   ├── dispatcher.py               # Event/cron/cadence dispatcher + cycle/storm/hop-depth protection + coalescing
│   ├── pipeline_view.py            # 3-shelf Director governance (Blocking Gates / Advisory / Background & Cron)
│   └── rsi_lifecycle.py            # shadow -> advisory -> blocking -> retired + replay + 30d utility telemetry
├── packs/                          # [Lane 8] Optional module packs
│   ├── memory/                     # Memora (Unicode+ACL), hybrid retrieval, CASE, 2-axis M6 lessons, auto-skills
│   ├── novelty/                    # Fixed graded_novelty, lock_in, audit-vs-breeding QD archive, concept analytics
│   ├── preflight/                  # FOREAGENT foresight, activation+sensitivity, surrogate, loss/ASHA monitors
│   ├── trust/                      # Fixed verifier_routing, harden, leakage, drift, stats, alpha spending, judgebench
│   ├── upstream/                   # Private base promotion, verified fullstate checkpoints, durable artifact pins
│   ├── review/                     # Configurable multi-agent review & arbitration waves, primary-source verifier
│   └── publish/                    # Configurable report routing, multi-mirror publication bundles, registry chains
├── clients/                        # [Lane 9] Generated Parity Clients + Onboarding Guide
│   ├── cli.py                      # `ll` CLI (4+2 verbs + wrap/adopt/stage/pipeline/port-test/guide)
│   ├── sdk.py                      # Python SDK with invisible idempotency/retry/fencing
│   ├── stdlib_mcp.py               # Zero-dep JSON-RPC 2.0 stdio MCP server
│   ├── http_server.py              # Local HTTP control plane (Unix socket / loopback)
│   └── guide.py                    # Concise ~250-word `ll guide` & harness SKILL.md / hook generators
├── web/                            # [Lane 9] Thin 3-Screen Built-In UI (Overview/Graph/Attempt, Pipeline, Approvals)
└── port_test/                      # [Lane 10] Contract Test Kit (`ll port-test <port> <adapter>`) + Fault Drivers

tests/                           # LoopLab 2.0 test suite
```

### 10.2 Ten Non-Overlapping Worker Ownership Slices (Parallel Stage B Execution)

**Zero-Conflict Integration Protocol:**
- **Step 0 (Contract Freeze):** Lane 1 lands `looplab/protocol/` + `looplab/core/ports.py` first (`M0`). All other 9 lanes code strictly against those frozen DTOs and `Protocol`s using in-memory reference fakes before wiring concrete adapters.
- **Exclusive Ownership:** No two workers edit the same directory. Schema changes go exclusively through Lane 1 PRs with versioned golden fixtures.

| Worker Lane | Exclusive Directory Ownership | Core Deliverables & Key Invariants Owned | Independent Acceptance Proof |
|---|---|---|---|
| **Lane 1: Protocol & Microkernel** | `looplab/protocol/`, `looplab/core/`, `tests/test_kernel_purity.py` | Immutable DTOs, 8-Port `Protocol` SPI, 4+2 command schema generator, pure state reducers, `protocol_rev`/`driver_term`/`claim_rev` leases, safe AST `blocking_if`, `<= 2 KiB` meter, honest `run_finish → COMPLETED`. | Pure-unit golden traces + AST/clean-venv `0 LLM imports` gate (passes without `openai`/`fastapi`/`numpy`). |
| **Lane 2: Authority Storage & Recovery** | `looplab/adapters/authority/`, `tests/test_authority_store.py` | `SQLiteAuthorityStore` (WAL, `synchronous=FULL`, Zero-FUSE probe, online backup, `store_incarnation_id` restore fence), `PostgresAuthorityStore` parity adapter, versioned migrations, atomic receipts+outbox+guards. | Idempotent retry, `409` mismatch, Postgres `40001` retry, backup restore fencing, FUSE mount refusal tests. |
| **Lane 3: Artifacts, Bash, Stage DAG & Workspace** | `looplab/adapters/artifacts/`, `looplab/runtime/`, `tests/test_bash_and_stages.py` | `BinaryCAS` (private non-writable materialization), Parquet `per_query` aligned store, `StageDAG` (`prep→train→eval→post`, hermetic cache, `--resume-from`), `ll stage begin/checkpoint/done`, `ll wrap`, `ll adopt <dir\|pid>`, drop-folder observer, ADR-14 untouched user `.git`. | Raw bash adoption, score-only resume with `REUSED` (0 re-train), CAS tamper detection, `git status` of user repo untouched. |
| **Lane 4: Compute & Multi-Slot Resource Allocator** | `looplab/adapters/compute/`, `tests/test_compute_allocator.py` | Generalized `ResourceSpec` (CPU, NVIDIA, ROCm, TPU, simulator), atomic gang allocator (`2+2`, `4`) with anti-starvation aging, `LocalProcessBackend` (subreaper/cgroup/Job Object), `UNKNOWN` reconciliation on crash, `Slurm`/`K8s`/`Ray`/`SSH` reference adapters. | Zero `CUDA_VISIBLE_DEVICES` string in `core/`, concurrent `4×1` & `2+2` gang reservation, `SIGKILL` recovery with `0` leaked slots. |
| **Lane 5: Dual-Contour Security, Isolation & Vault** | `looplab/adapters/isolation/`, `tests/test_security_isolation.py` | `owner_auth` (`operator_agent` never blocked by driver locks + `protocol_rev++`), capability vector prober (`L0`..`L2-Blind-Vault`), `L1-Sealed` (`age`/X25519), `L2-Blind-Vault` mTLS + data-only prediction judge + pre-read ticket burn. | Owner overrides active worker lock; worker fails to forge owner header; negative read/write/device probes refuse (`412`); pre-read burn survives crash. |
| **Lane 6: Cross-Domain Knowledge Graph & Sync** | `looplab/adapters/knowledge/`, `tests/test_knowledge_graph.py` | `SQLiteKnowledgeStore` (`(namespace_id, entity_id)`, global `Concept`, `Domain`, first-class `Problem` + `ProblemOccurrence`, 2-axis `Lesson`, dynamic FK registries, pre-retrieval ACLs, Unicode FTS5, monotonic watermark) + Obsidian/Wiki/Confluence-KB bidirectional sync. | Cross-domain 1-query test (`recsys`+`search`+`embeddings`), `Problem` full lifecycle, pre-retrieval ACL leak test, backwards-watermark refusal, KB round-trip conflict test. |
| **Lane 7: Blade/Module Engine & Director Governance** | `looplab/blades/`, `tests/test_blades_engine.py` | Dynamic `BladeRegistry` (safe YAML + `entry_points` without untrusted import), event/cron/cadence dispatcher, static cycle rejection + hop-depth storm caps + circuit breaker, `ll pipeline` 3-shelf view, RSI `shadow→advisory→blocking→retired` + 30d telemetry. | `classic-ml-fast` verified `0 ms` pre-run blocking overhead; `blocking_if` safe AST rejects `eval`/`__import__`; cycle/storm tests pass; dynamic blade install with 0 core edits. |
| **Lane 8: Unpacked v1 Packs & Heterogeneous Wave Pool** | `looplab/packs/`, `looplab/adapters/agents/`, `tests/test_packs_trust_and_waves.py` | `pack:memory`, `pack:novelty` (fixed `grade_novelty`), `pack:preflight`, `pack:trust` (fixed `route_after_verification`, `SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT` 5-wave embargo + side-channel suppression, `judgebench`), `pack:upstream`, open YAML `AgentBackend`, optional `looplab-worker-pool` (`6 Codex + 6 Kimi` semaphores, quorum, arbiter). | Cross-pack synergy end-to-end test (`REFUTED_DESIGN_INSTANCE` != direction ban, `NOT_RUN != CLEAN`), 12-worker simulated wave with 429 + 2 hangs hitting quorum `>=8/12`, alpha spending & embargo side-channel tests. |
| **Lane 9: Generated 4+2 Clients, Publishers & Thin UI** | `looplab/clients/`, `looplab/adapters/delivery/`, `looplab/web/`, `tests/test_clients_and_delivery.py` | Generated `ll` CLI, Python SDK, zero-dep stdlib MCP, local HTTP server, `ll guide` (~250 words) + `SKILL.md` / harness hook generators (`AGENTS.md`, `PreToolUse`, `Stop`), `mlflow` live sink, `PublicationOutbox` + Confluence `human_approval` + `readback` worker, thin 3-screen UI (Banded Grid-Pack + Auto-Collapse, Pipeline, Approvals). | 4-transport parity suite (CLI = SDK = MCP = HTTP), `status <= 2,048` UTF-8 bytes under 1,000-exp overflow, publish blocks without human approval and flags `partial` on readback mismatch. |

### 10.3 Evidence-Based Milestones & Mandatory Acceptance Gates (`R1–R8` + Gates 0–7)

| Milestone | Scope | Hard Exit Gate |
|---|---|---|
| **M0: Frozen Contracts** | Lane 1 protocol DTOs, 8-Port SPI, DDL, fixtures | `test_kernel_purity` green (0 LLM imports); all 10 lanes compiling against frozen contracts. |
| **M1: CPU Vertical Slice** | `start → wrapped/staged bash → protected score → auto-compare → status (<=2 KiB) → finish (COMPLETED)`, SQLite, CAS | Offline CPU run passes without LLM keys/network; lost-reply retry creates 0 duplicates; user `.git` untouched; `classic-ml-fast` pre-run blocking overhead = 0 ms. |
| **M2: Stage DAG, Recovery & Resource Leases** | Hermetic stage cache, `--resume-from`, `ll adopt`, `PerDevice` gang allocator, `UNKNOWN` reconciliation | Crash/SIGKILL matrix passes; score-only resume reuses `train` with 0 re-run; `2+2` gang allocation deadlock-free. |
| **M3: Global Knowledge & Blade Governance** | Cross-domain `Concept`/`Domain`/`Problem`, pre-ACL FTS5, dynamic `BladeRegistry`, safe `blocking_if`, 3-shelf `ll pipeline` | 1-query cross-domain join works; `Problem` lifecycle + ACL negative leak tests pass; dynamic blade installs with 0 core edits. |
| **M4: Unpacked Packs, Waves & Publishers** | `pack:{memory,novelty,preflight,trust,upstream}`, `6+6` `worker-pool`, MLflow live sink, Confluence approval+readback | Cross-pack synergy & `judgebench` tests pass; `6+6` wave survives 429/hangs; `publish` requires approval and verifies readback. |
| **M5: Isolation, Blind Vault & Live Hardware** | `L1-Sealed`, `L2-Host`/`Container`/`Blind-Vault`, Postgres parity, live multi-GPU (`1+3`, `2+2`, `10+10`) DDP & Slurm/K8s | Negative security probes pass (`412` on unsupported tier); live multi-GPU SIGKILL yields 0 leaked GPUs & `<10 s` overhead; Postgres passes identical `AuthorityStore` contract suite. |
| **M6: Gate 0 Value A/B & Controlled Cutover** | Controlled A/B vs raw bash + fresh agent adoption test (Codex + Claude Code/Antigravity) + v1 shadow replay | **Gate 0:** LoopLab reduces false positive claims & duplicate compute at `<= 10%` healthy overhead. **Gate 2:** fresh agent with only ~250-word `ll guide` runs naturally with `0` `Start-Sleep`, `100%` honest `COMPLETED`, and automatic science. |

### 10.4 Shipped Implementation & `R1–R8` Verification Matrix

| Invariant | Shipped Modules (`looplab/`) | CPU-Verified Status | External / Live Cutover Boundary |
|---|---|---|---|
| **R1: Zero-LLM Kernel & Standalone CPU Path** | `protocol/*`, `core/*`, `bootstrap.py`, `clients/*` | **SHIPPED & CPU-VERIFIED:** `0` third-party/LLM/domain imports in `core`/`protocol`; editable + wheel CLI (`ll serve`, `ll ui`, `ll mcp`) verified offline. | None (self-contained on Python 3.11+ & SQLite 3.45+). |
| **R2: Transactional Authority, Leases & Crash Recovery** | `adapters/authority/*`, `core/leases.py`, `runtime/supervisor.py`, `adapters/compute/local_process.py` | **SHIPPED & CPU-VERIFIED:** Atomic receipts+outbox+guards, contiguous public cursor, obligation lease renewal up to 8 h, `SIGTERM` socket cleanup, `ll recover-local`. | Live PostgreSQL server cluster (`postgres_store.py` tested via DBAPI parity double). |
| **R3: Dual-Contour Owner vs Isolated Worker & Vault** | `adapters/isolation/{owner_auth,profiles,backends,protected_vault,blind_vault}.py` | **SHIPPED & CPU-VERIFIED:** Owner never blocked by worker locks; `0600`/no-symlink vault enforcement; pre-read burn; fail-closed `412` on unavailable contours. | Host root `L2-Host` principals / container runtime (`Docker`/`Podman`) and remote mTLS vault host. |
| **R4: 8-Port SPI, Safe Discovery & Contract Suite** | `core/ports.py`, `port_test/*`, `pyproject.toml` | **SHIPPED & CPU-VERIFIED:** 21 Python entry points + declarative YAML discovery without untrusted import; `ll port-test` conformance suite green. | Vendor-specific cluster schedulers (`Slurm`/`K8s`/`Ray` live clusters). |
| **R5: Cross-Domain ACL Knowledge Graph** | `adapters/knowledge/{sqlite_kg,sync_connectors}.py` | **SHIPPED & CPU-VERIFIED:** `(namespace_id, entity_id)`, `Concept`/`Problem`/2-axis `Lesson`, pre-retrieval ACL FTS5, idempotent `RegistryJournal` projection. | Live external Confluence KB / Wiki sync endpoints. |
| **R6: Event/Cron Blade Engine, Schema Acceptance & Governance** | `blades/*`, `runtime/acceptance.py`, `web/*` | **SHIPPED & CPU-VERIFIED:** Safe AST `blocking_if`, `SchemaReadbackVerifier` + `WaveManifestVerifier` wired by default, 3-shelf `ll pipeline show/set/run`, timer watermarks. | Out-of-process remote blade workers over network TLS. |
| **R7: Statistical Rigor, 5-Wave Alpha Spending & Lockbox** | `packs/trust/{stats,alpha_spending,harden,leakage,judgebench}.py`, `adapters/isolation/protected_vault.py` | **SHIPPED & CPU-VERIFIED:** Unified `ProtectedVault` + `AlphaSpendingLedger` (5 Holm waves `0.025` + one-shot final lockbox `0.025`, embargo side-channel suppression, `score`↔`invalidate` race guard). | Protected production holdout dataset files mounted on isolated judge host. |
| **R8: FreeHand Bash, Stage DAG, Gang Waves & Universal Packs** | `runtime/{stage_dag,managed_stage,bash_reconcile,workspace,multi_arm}.py`, `adapters/compute/allocator.py`, `adapters/agents/*`, `packs/{upstream,review,publish}/*` | **SHIPPED & CPU-VERIFIED:** Untouched user `.git`, score-only reuse, active-pin cleanup refusal, simulated `1+3`/`2+2`/`10+10` GPU waves (`0%` GPU), `ReviewPanel` lease renewal & post-restart cleanup, `PublicationBundleCoordinator` causal Confluence/multi-mirror recovery. | Physical multi-GPU hosts, live Confluence Cloud REST v2 space/tokens, production object-store bucket, live LLM CLI credentials. |
