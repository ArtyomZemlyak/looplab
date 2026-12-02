"""LoopLab — autonomous ML/DS research engine.

The package is organised as the subpackage tree the implementation plan
(``06-implementation-plan.md``) always targeted:

    core/      foundation — domain models, config, the LLM layer, parsing, low-level utils
    events/    files-as-truth — append-only event store, fold/replay, projections, exporters
    runtime/   process execution — sandboxes, command evaluation, environment prep
    tools/     agent-facing tools + the retrieval/knowledge plumbing behind them
    agents/    the LLM personas (Researcher/Developer/Strategist/…) and their drive loops
    search/    candidate-selection policies, operators, search-space helpers
    trust/     gates + monitors that keep results honest (anti-hack, leakage, CV, redaction)
    engine/    the orchestrator loop and its cross-run memory
    adapters/  task types the engine can drive (toy, dataset, MLE-bench, repo, …)
    serve/     the UI server, assistant and read-only views over run data

Entry points (``cli``, ``bench``, ``sweep``) stay at the package root so
``python -m looplab.cli`` and the console scripts keep working.

Backward compatibility: every pre-split flat import (``import looplab.models``,
``from looplab.orchestrator import Engine``, ``monkeypatch.setattr("looplab.sandbox.X", …)``)
still resolves — a meta-path finder below lazily aliases ``looplab.<name>`` to its new
canonical location, returning the SAME module object, so patching either path patches both.
"""

import importlib
import importlib.abc
import importlib.util
import sys

__version__ = "0.1.0"

# old flat module name -> its subpackage today (kept in sync by tests/test_package_layout.py)
_LAYOUT = {
    "maintainer": "agents",
    "upstream": "engine",
    "upstream_state": "engine",
    "upstream_spec": "engine",
    "upstream_workspace": "engine",
    "code_repo": "engine",       # doc 79: the run-owned private code repository (git plumbing)
    "code_identity": "engine",   # doc 79: per-attempt commits, base lineage, code status
    "code_export": "engine",     # doc 79: export the run's code to the task repo as a branch
    "code_worktree": "engine",   # doc 79: external-agent worktrees and patch overlays
    "code_foreign": "engine",    # doc 79 §4: a foreign git branch merged onto the run's base
    "code_origin": "engine",     # doc 79: the first base parented on the operator's source HEAD
    "upstream_gate": "engine",
    "upstream_evidence": "core",
    "upstream_tools": "tools",
    "_base": "tools",
    "_log_index": "serve",   # scaffolding shared by the two incremental log indexes (doc 25 SC-04)
    "_mcp_transport": "tools",
    "_pathsafe": "core",
    "_runcache": "tools",
    "ablation": "engine",
    "activation": "engine",
    "advisory_payloads": "core",  # bounded canonical forms for untrusted advisory sidecars (memos/reports)
    "npyio": "core",     # pickle-free .npy/.npz reader for per-query uploads (doc 81)
    "paired": "trust",   # paired, user-clustered comparison statistics (doc 81)
    "agent": "agents",
    "external_harness": "agents",   # the external coding agent's brief (developer backend)
    "providers": "agents",  # the providers every agentic role shares (split out of factory 2026-09-06)
    # The four modules `roles.py` split into on 2026-09-08 (doc 25 AG-02). `roles.py` re-exports the
    # first three; `toy_roles` is named directly by its importers, because the calibration envelope
    # identifies the toy pair by dotted path and one live spelling is the point.
    "role_prompts": "agents",   # the role prompt fragments + the suffix assemblers, moved VERBATIM
    "state_brief": "agents",    # the board prompt window + `_state_brief`: what a proposal role SEES
    "role_wrappers": "agents",  # WrapsResearcher/WrapsDeveloper/bind_state_on + ValidatingDeveloper
    "toy_roles": "agents",      # the offline ToyResearcher/ToyObjectiveDeveloper backends
    "propose_receipts": "agents",  # the propose receipt scope, by call (doc 69 69.37)
    "developer_backends": "agents",  # the three developer-backend wirings `make_roles` composes (RA-01)
    "perception": "adapters",  # bounded on-disk data perception shared by dataset_task + repo_task
    "task_warnings": "adapters",  # advisory submit rule, re-exported unchanged through tasks
    "concept_brief": "agents",  # concept-authoring text/filter, re-exported by state_brief and roles
    "task_schema": "adapters",  # the composable/legacy task-schema front-end `normalize_task`,
                                # extracted from `tasks.py` on 2026-09-08 (doc 25 RA-01's cap)
    "mlebench_extras": "adapters",  # the two official MLE-bench extras as post-run instruments (doc 52 row 22)
    "mlebench_campaign": "adapters",  # the ≥3-seed mean ± SEM campaign table (doc 52 row 23)
    "prior_citations": "events",  # the prior citation-rate instrument over prior_injected + memory_read
    "run_mirror": "events",  # durable copy of tmpfs run dirs + verified restore (`looplab run-mirror`)
    # The three CORPUS instruments behind `looplab/cli/corpus_cmds.py`: each is the READ a backlog
    # marker says must exist before its decision may be taken, and each decides nothing itself.
    "belief_key_split": "events",  # concept-equal card groups the seed-TEXT belief key splits
    "card_ladder": "events",       # ladder depth + the undercut rule's stated trigger
    "research_episode": "events",  # DR-01: which research questions a run settled, as a projection
    "asha_curve": "events",        # whether any run published a rung curve ASHA could halve
    "concept_authorship": "events",  # how much of each proposer's authored concept set survived the classifier
    "bundle": "engine",  # the RO-Crate reviewer bundle export (doc 52 row 23); composes events + engine, so not `events`
    "plan": "engine",  # the PLAN artifact + the endgame reserve the dispatcher honours (doc 52 row 18)
    "attribute_sites": "engine",  # the Engine attribute declaring-site registry (doc 52 row 21)
    "established": "agents",
    "answered_by_context": "agents",
    "agents_md": "tools",
    "appconfig": "core",
    "envsafe": "core",   # the secret screen + the DECLARED ENVIRONMENT rule all three levels share
    "containment": "core",  # `contain(reason, exc)`: the countable contain-and-continue (doc 52 row 14)
    "research_record": "core",  # exact-span EvidenceItem, retrieved literature, the claim join (doc 52 row 16)
    "phase_events": "core",     # inner agent phases as DIAGNOSTIC events through an engine-installed sink
    "evidence": "core",  # the ONE untrusted-evidence envelope: label + guard sentence + fence
    "evaluator_identity": "core",
    "binary_cas": "core",
    "display_prose": "core",
    "retry_inputs": "core",
    "claim_premises": "core",
    "execution_scope": "core",
    "external_telemetry": "core",
    "external_work_state": "core",
    "metric_behavior": "core",
    "metric_profile": "core",
    "operator_directions": "core",
    "run_relocation": "core",
    "work_intents": "core",
    "source_capture": "events",
    "cluster": "runtime",
    "cluster_rpc": "runtime",
    "cluster_worker": "runtime",
    "board_context": "agents",
    "developer_options": "agents",
    "best_of_n_pilot": "search",
    "policy_replay": "search",
    "cluster_attempt": "engine",
    "external_skill_source": "engine",
    "operator_notes": "engine",
    "repair_slots": "engine",
    "appstate": "serve",
    "agent_ack": "serve",
    "agent_handoff": "serve",
    "agent_lifecycle_filter": "serve",
    "pending_inject": "serve",
    "report_review": "serve",
    "research_notices": "serve",
    "agent_activity": "serve",  # process-local authenticated harness-read observations, not liveness
    "intake_notices": "serve",  # what the command intake did to authored text, said on the receipt
    "runtime_params": "serve",  # a node attempt's configuration documents as a flat table (doc 77)
    "agent_events": "serve",    # the external agent's wake-up outbox, long poll and notification hook
    "command_identity": "serve",
    "command_receipt": "serve",
    "code_from": "serve",       # doc 79: the one code_from conversion (intake + overlay preview)
    "external_attention": "serve",
    "assistant_language": "serve",
    "result_notices": "serve",
    "report_summary": "serve",
    "run_result_summary": "serve",
    "principal": "serve",      # who is asking, and the one portfolio-visibility decision
    "node_activity": "serve",  # generation-scoped public building/queue/evaluation projection
    "eval_occupancy": "events",  # durable eval-start/terminal occupancy analytics
    "question_board": "tools",   # the Developer/Researcher read of the open-question board
    "token_spend": "events",     # `looplab tokens`' per-phase split of the llm_usage ledger
    "fidelity_agreement": "events",  # `looplab fidelity-agreement`: cheap vs full ranking (doc 68 68.5)
    "parked_requests": "events",  # which operator requests wait for a node slot (doc 68 68.8)
    "git_export": "events",      # `looplab export-git`: the node DAG as git history (doc 67 67.15)
    "node_import": "events",     # the ONE cross-run import snapshot, server + launch (doc 67 67.2)
    "seed_from_run": "engine",   # `Settings.seed_from_run`: a new run seeded from a prior node (67.2)
    "run_boundary": "engine",    # the prior-run ladder + the drain rules, CLI and server (68.3b)
    "headroom": "core",          # a run's gain over the task's declared baseline/target (67.14)
    "attention": "serve",
    "archive": "search",
    "artifacts": "serve",
    "paid_work": "serve",
    "paid_ledger": "serve",  # ...its claim→terminal receipt half, shared by the paid routes (doc 25 SR-01)
    "api_reference": "serve",  # the HTTP API reference generated from app.openapi() (doc 52 row 25)
    # the three services `routers/misc.py` used to host (review 2026-09-22, SRV2-13 / doc 50 SR-04)
    "authoring_store": "serve",    # files-as-truth authoring: bounded listing + operation receipts
    "llm_probe": "serve",          # the paid LLM-health probe and its app-local replay registry
    "memory_projection": "serve",  # the Memory panel's bounded, allow-listed read model
    "settings_ui_schema": "serve",
    "asset_brief": "tools",   # PART IV D1 bounded local asset/prior-art brief
    "audit": "engine",   # engine audit/trust-emitter mixin
    "concept_cadence": "engine",  # PART IV/V concept re-tag + snapshot mixin (doc 25 EC-09)
    "concept_capsules": "engine",  # durable per-run concept record + portfolio views (doc 25 EM-10)
    "knowledge_views": "engine",  # the PUBLIC cross-run knowledge read model (doc 25 XP-01/TO-09 §6.6)
    "concept_shelf": "engine",   # the per-run concept surface the memory views sort by
    "concept_graph": "search",   # PART IV D5 concept vocabulary + axis-DAG + curated skeletons
    "concept_analytics": "search",  # ...its pure coverage/metrics/alarm read-models (doc 25 SE-09)
    "concept_lens": "search",    # ...the hierarchy/lens view projections the UI reads (same split)
    "concept_map": "search",     # ...consolidation + the build_concept_map entry (same split)
    "concept_tagging": "search",  # ...the heuristic + LLM taggers (same split)
    "concept_projection": "search",  # receipt/lifecycle-aware CURRENT membership boundary
    "coverage": "search",
    "graded_novelty": "search",   # PART IV D3 graded novelty + failed-direction re-exam (advisory)
    "lock_in": "search",   # PART IV D7 action-space lock-in detector (offline)
    "novelty_recall": "search",   # PART IV E3 novelty-gate recall / paraphrase-leak diagnostic (offline)
    "research_targeting": "search",   # PART IV D2 axis-structured research targeting (offline)
    "taxonomy_dedup": "search",   # PART IV D4 taxonomy-aware board dedup analysis (offline)
    "cross_run_context": "engine",  # shared skeleton of the live cross-run builders (doc 25 EC-01)
    "crash_repair": "engine",
    # The CUDA probe the speculation calibration runs (doc 25 AG-02). It MOVED from `agents/` down
    # into `core/` on 2026-08-14 so `runtime/sandbox.py` can name it without importing `agents` —
    # a MOVE, so the stem is unchanged here and only its package moves; the retired DOTTED path
    # `looplab.agents.calibration` is routed in `_RENAMED` below.
    "calibration": "core",
    "loop_options": "agents",  # the typed drive_tool_loop options bundle (doc 25 AG-01)
    "memory_window": "core",   # one bounded JSONL snapshot/receipt for human and agent memory readers
    "cadence": "engine",     # the shared since-last node-count gate (doc 25 EC-07)
    "claims": "engine",
    "claims_health": "engine",  # ...its source-row/read-health leaf (doc 25 EM-01 split)          # PART IV cross-run Step 4: evidence-grounded claim assessments (read-model)
    "claims_assessments": "engine",  # ...the lessons+research verdict projections (same split)
    "claims_retrieval": "engine",  # ...and its context-pack/retrieval top (same split)
    "claim_key": "engine",       # PART IV cross-run §21.20.13: structured scope+polarity-safe claim key
    "claim_steward": "engine",   # PART IV cross-run §22.4: agentic claim curator (LLM proposes ratify/reject/pin)
    "concept_registry": "engine",# PART IV cross-run CR1a: concept UID + alias resolver (merge/purge/split)
    "concept_steward": "engine", # PART IV cross-run §21.20.13/§22.4: agentic taxonomy curator (LLM proposes)
    "cross_run_index": "engine", # PART IV cross-run Step 1/CR0: run passport + facts, deterministic rebuild
    "task_kinds": "core",       # shared launch/backend defaults used by generated and interactive configs
    "task_facets": "engine",     # PART IV cross-run §21.20.2: agentic task faceting overlay (off the index)
    "governance_health": "engine",  # PART IV cross-run: paid-curation ledger health / fail-closed gates
    "memory_stores": "engine",  # the ONE registry of the stores under memory_dir (ENG3-07)
    "governance_protocol": "engine",  # the shared governance transaction: the durable ledger APPEND and the governed-projection re-entry (doc 25 EM-05/EM-08)
    "steward_invocation": "engine",  # PART IV cross-run: agentic steward invocation/session bookkeeping
    "curation_protocol": "engine",  # the FINALIZE at-most-once paid-curation transaction (doc 25 EM-03)
    "concept_tidy": "engine",      # the cross-run concept RATIFICATION stage (§22.4)
    "concept_tools": "tools",    # PART V Phase 2a: assistant-editable cross-run concept taxonomy (merge/purge/split, gated)
    "cross_run_tools": "tools",  # PART V §22: read-only cross-run knowledge tool for the agent tool-loop
    "assistant": "serve",
    "assistant_watch": "serve",  # the durable always-on watch record + scheduler (F4): a wake-up outlives its HTTP request, so the instruction is stored rather than held in a timer
    "assistant_commands": "serve",
    "capability_store": "serve",  # the bearer-capability store core shared by ShareStore/ReviewStore (doc 25 SC-10)
    "atomicio": "core",
    "hint_directives": "core",
    "best_of_n": "search",
    "card_ledger": "events",  # the derived Card ledger: receipt bounds + derive_cards (doc 25 EV-01)
    "card_reservation": "engine",  # the Card RESERVATION/receipt ledger + id allocators (doc 25 ES-01)
    "speculation_gate": "engine",  # the calibrated speculation ENVELOPE + its runtime record (doc 25 ES-01)
    "card_selection": "search",  # Card-backed candidate election and ownership receipts
    "cards": "core",          # card identity: digests, ownership receipts, provenance (doc 25 CO-02)
    "claimpin": "core",       # the claim/citation predicate evaluator both index guards share (doc 44)
    "bg_tasks": "runtime",
    "classification": "adapters",
    "cli_agent": "agents",
    # the in-flight card-build head — derived, never folded, sibling of belief_projection
    "authoring_projection": "events",
    "belief_projection": "events",   # derived belief view over the card board (doc 25 CO-11)
    "comment_projection": "events",
    "command_eval": "runtime",
    "numeric_contract": "runtime",  # `expect.numeric`: a declared relation the engine evaluates (doc 52 row 24)
    "command_observation": "serve",
    "code_freshness": "serve",   # is this server process still running the code on disk
    "comparison": "core",
    "concepts": "core",       # canonical concept identity + materialization integrity contracts
    "concept_frame": "serve",   # bounded versioned concept frames served to the UI
    "concept_lens_service": "serve",   # the paid concept-lens subsystem `routers/runs.py`
                                       # shed (doc 25 SR-04)
    "config": "core",
    "volatile_fs": "core",
    "confirm": "trust",
    "confirm_phase": "engine",   # engine confirm mixin ("confirm" is taken by trust/confirm.py)
    "noise_floor": "engine",     # the eval noise-floor probe (doc 52 row 11)
    "eval_canary": "engine",     # the opt-in eval canary preflight (`Settings.eval_canary`)
    "settled_recovery": "engine",  # an `ok` settle whose terminal a dead process never wrote
    "context_budget": "core",
    # the HTTP control-payload validator `run_commands.py` shed (doc 25 SC-01) — registered so the
    # package-layout audit sees it and the flat `looplab.control_validation` alias resolves
    "control_validation": "serve",
    "node_comparison": "serve",  # generation-bound measured node comparisons, no evaluation
    "costs": "engine",
    # ONE money sentence in one place (§288). Named here rather than left on disk because
    # the layout map is what says a module exists on purpose; §313 found this one missing
    # from it two sections after it shipped, by running the whole suite.
    "costs_text": "core",
    "critic": "trust",
    "cross_run": "trust",   # cross-run identity/scope-boundary checks among the trust monitors
    "cv": "trust",
    "drift": "trust",   # deterministic distribution-shift detector, advisory (docs/BACKLOG.md §15)
    "harden": "trust",
    "dataset_task": "adapters",
    "deep_research": "agents",
    "deps": "runtime",
    "deletion_service": "serve",
    "deletion_transaction": "serve",
    "dev_probe": "tools",      # F2: the Developer's bounded probe (no write, no exec, fenced)
    "dev_commands": "tools",   # operator-pinned Developer commands in disposable workspaces
    "digest": "events",
    "durable_op": "serve",     # the shared reset/deletion receipt + quiescence kit (doc 25 SC-06)
    "edit_match": "tools",
    "env_inspect": "tools",
    "errors": "core",
    "eval_dispatch": "engine",
    "eval_contract": "engine",  # what a run's numbers were measured BY (docs/BACKLOG.md §0.6)
    "run_capacity": "engine",   # doc 75 UX-05: is there work left for a finished run under new settings
    "comparability": "engine",  # THE COMPARABILITY KEY: what two numbers must SHARE before their
    #                             values may be ordered — the composition of the measured inputs,
    #                             the declared ComparisonContract and the inferred eval contract,
    #                             plus the tri-state where an absent key is `unknown` and never
    #                             `same` (docs/BACKLOG.md §0.6b). It is POLICY over the runtime's
    #                             `metric_inputs` capture, which is the same split `metric_subject`
    #                             already has between what the eval records and what the engine
    #                             decides with it.
    "fence": "core",           # the shared durable writer-fence protocol (doc 25 CO-01)
    "judge": "trust",         # one structured-judge invocation (doc 25 CT-09)
    "factory": "agents",      # the agent/role composition root (doc 25 RA-01)
    "preflight": "agents",    # the pre-run LLM endpoint/credential reachability check
    "findings": "trust",      # one trust-finding shape + the gate namespaces (doc 25 CT-10)
    "fitness": "core",
    "code_blocks": "core",  # the code-block ablation's unit + cut (doc 67 67.5), pure so the fold checks it
    "idea_report": "core",
    "eval_stages": "engine",
    "eventstore": "events",
    "evaluate": "engine",
    "engine_proc": "serve",
    # WHO MAY SAY WHAT A FAILED EVAL FAILED OF (2026-08-20) — the ownership split, the
    # diagnostician's contract and `unclassified`. Registered here for the reason the shim exists
    # at all: these modules are PATCH SEAMS, and a name this map has forgotten resolves to a
    # second module object, which would make every existing monkeypatch a silent no-op.
    "failure_diagnosis": "engine",
    "finalize_scope": "events",   # the finalize-scope read side (doc 25 XP-07)
    "finalize_protocol": "events",  # finalize step/suffix vocabulary, writer+readers (doc 25 SE-01)
    "finalize": "engine",
    "foresight": "search",
    "gate": "trust",
    "genesis": "engine",
    "gitenv": "core",
    "git_tools": "tools",
    "hardware": "core",
    "hints": "agents",
    "holdout": "engine",
    "hybrid_merge": "search",
    "htmlview": "events",
    "http": "serve",             # the shared control-plane JSON body parser (doc 25 SR-05)
    "jobs": "serve",
    "jsonlio": "core",          # generic JSONL store I/O (doc 25 EV-12)
    "jsonutil": "core",         # canonical JSON bytes for receipt preimages (doc 25 SE-08)
    "jupyter": "serve",
    "kaggle_dl": "adapters",
    "knowledge_tools": "tools",
    "launch": "serve",
    "leakage": "trust",
    "lesson_guard": "trust",   # PART IV D6 lesson over-generalization guard (advisory)
    "lesson_hygiene": "engine",  # lesson consolidation/contradiction/retrieval (doc 25 EM-10)
    "lessons": "engine",
    "lifecycle": "serve",      # the UI server's ONE ordered lifespan (review 2026-09-22, SRV1-06)
    "lessons_distill": "engine",
    "lessons_priors": "engine",
    "lessons_reconcile": "engine",
    "latebind": "core",
    "literature": "tools",
    # the watchdog judges' bounded log reader + metric series — a `tools` provider like any other,
    # registered so the flat `looplab.log_tools` alias resolves and the layout audit stays exhaustive.
    "log_tools": "tools",
    "clock": "tools",      # the loop clock + `remaining_time` tool (doc 52 row 15)
    "service_reaper": "serve",
    "llm": "core",
    # the shared paid-call concurrency boundary is a canonical core module; registering
    # it keeps both the package-layout audit and the supported flat import alias exhaustive.
    "llm_broker": "core",
    "llm_budget": "core",  # the reserve-commit run budget the broker meters at borrow (doc 52 row 15)
    "llm_streaming": "core",
    "llm_toolcall": "core",
    "llm_transient": "core",
    "llm_context": "serve",
    "localize": "engine",
    "log_pages": "serve",
    "mcp_tools": "tools",
    "memora": "tools",
    # deterministic recovery of a metric the eval already produced, for a node that failed for
    # some other reason (doc: docs/guide/tasks.md "Metric salvage")
    "metric_salvage": "engine",
    # what KIND of number a run's champion metric is, for the /api/runs row that publishes the
    # number and nothing that could qualify it (the complement of memory.unreliable_metric_ids)
    "champion_caveats": "engine",
    "memory_tools": "tools",
    # what of the cross-run memory is attributable to ONE run, and may go when that run is deleted
    "memory_cascade": "serve",
    "memory": "engine",
    "metrics_adapters": "serve",
    "mlebench": "adapters",
    "mlebench_grade": "adapters",
    "mlebench_split": "adapters",
    "mlebench_prep": "adapters",
    "mlebench_real": "adapters",
    "mlflow_export": "events",
    "models": "core",
    "notebook": "events",
    "node_build": "engine",
    "node_evidence": "core",
    "novelty": "engine",
    "numeric": "core",
    "operators": "search",
    "options": "engine",
    "orchestrator": "engine",
    # A Researcher wrapper (a search policy), not a UI component. NOTE this entry only aliases
    # the FLAT `looplab.panel`; `_CompatFinder` refuses dotted names, so `looplab.serve.panel`
    # is deliberately NOT aliased — the in-repo callers were repointed instead.
    "panel": "search",
    "parse": "core",
    "pathsafe": "core",
    "patch": "tools",
    "perm_modes": "tools",
    "policy": "search",
    "profile": "core",
    # the owner-token boundary: minted-on-a-shared-origin control-plane auth, read by both the
    # HTTP app and `serve/tui_api.py`, so it is a canonical serve module rather than a helper.
    "owner_token": "serve",
    "projects": "serve",
    "protocol": "serve",
    "prompts": "core",
    "proposal_cues": "engine",
    "proxy": "search",
    # keep the bounded Card DTO boundary canonical; an unregistered serve module fails
    # the package-layout audit and also breaks the supported ``looplab.public_cards`` legacy alias.
    "public_cards": "serve",
    "reachability": "agents",  # task-aware inventory of reachable LLM consumers at run start
    "repo_reader": "agents",   # the ONE rule for "may this read-only role open the task's source?"
    "read_fence": "runtime",   # the source-tree read fence: the generated per-run sitecustomize
    "metric_subject": "runtime",   # what a recorded metric is a claim ABOUT: the subject
    #                              binding the eval captures at the score stage's start
    "metric_inputs": "runtime",    # the MIRROR: what a recorded metric was measured AGAINST — the
    #                              content identity of the operator's declared `eval.inputs`,
    #                              captured at the metric read by the SAME binder with the two
    #                              policies inverted (no confinement, no freshness floor)
    "read_allowlist": "runtime",   # the ONE derivation of what an eval may read, from the
    #                              operator's declared mounts
    "landlock": "runtime",         # the kernel read allow-list applied at the launch
    "seccomp": "runtime",          # the kernel syscall policy applied at the launch (doc 52 row 28)
    "stage_identity": "runtime",   # what a stage RAN ON and what it MADE: the reuse key a cache
    #                              would consult + the produced artifacts' content identity
    "effective_config": "core",  # doc 79: hyperparameters an eval actually ran with, by source
    "applied_params": "runtime",   # what the CONFIGURATION that ran said the declared coordinates
    #                              were worth, bound at the metric read
    "effective_batch": "runtime",   # what the training PROCESS recorded about the one
    #                              coordinate a document cannot speak for, at the same read
    "param_carriers": "core",      # the ONE reading of what number a configuration DOCUMENT
    #                              assigns a declared dotted path (shared by the guard and the record)
    "readmodel": "events",
    "receipts": "core",         # the one bounded-receipt-count rule (doc 25 EM-12)
    "redact": "core",
    "regime_contrast": "engine",   # what a run's nodes say about the implementation regimes it tried
    "regression": "adapters",
    "repair_verify": "engine",  # did a repair DO what its rationale said? (deterministic rung)
    "replay": "events",
    # The fold's handler families split out of `replay` (review 2026-09-22, EVT-12), and the
    # context/generation vocabulary they all read.
    "replay_ctx": "events",
    "replay_concepts": "events",
    "replay_journals": "events",
    "replay_cards": "events",
    "replay_selection": "events",
    "replay_requests": "events",
    "stop_account": "events",
    "repo_developer": "adapters",
    "repo_task": "adapters",
    "repo_write_tools": "adapters",
    "report": "serve",
    "research_cadence": "engine",
    "researcher_stack": "search",   # the ONE researcher-wrapper stack rule: launch, pool, BOHB switch
    "reset_route": "serve",
    "reset_transaction": "serve",
    "resources": "engine",  # resource-envelope and Card footprint scheduling helpers
    "gpu_queue": "engine",
    "failure_forensics": "core",
    "attempt_logs": "engine",  # the earlier attempts' logs, kept aside when a node's workdir is rebuilt  # the parsed root exception / signals / exit codes of a failed eval
    "reposcout": "tools",
    "retrieval": "tools",
    "reviews": "serve",
    "reward_hack": "trust",
    "scan_receipt": "trust",   # the per-node trust_scan receipt + its reader-side default
    "roles": "agents",
    "run_commands": "serve",
    "run_files": "serve",
    "run_projections": "serve",   # the run-list projections AppState now owns (doc 25 SR-12)
    "router_wiring": "serve",   # router mount order + the late-bound `srv.*_fn` registry (doc 25 XP-05)
    "receipt": "core",   # the RECEIPT tier: a durable operation's identity/phase machine (doc 34 D-01)
    "run_deletion": "core",
    "run_discovery": "core",  # which directories under a runs root are runs, at any depth
    "run_generation": "events",   # one event-log generation's token (moved down from serve 2026-09-29)
    "run_identity": "core",   # the two run-identity shapes: grouping vs cascade attribution
    "run_ref": "core",        # canonical nested run addresses and their safe resolver
    "run_lifecycle": "engine",  # the run dir's lifecycle fences + config-write lock, moved DOWN out
                                # of `serve/` so `tools/` takes its defaults downward (doc 25 XP-03)
    "run_proposal": "core",   # the ONE launch-proposal schema the CLI, TUI and Web planners share
                              # (doc 27); `core` because those three sit in three packages
    "run_reset": "core",
    "node_diff": "tools",   # what actually differs between two nodes: code, params proposed vs applied
    "run_tools": "tools",
    "machine_runs_tools": "tools",
    "run_control_tools": "tools",   # the assistant's run-MUTATING provider (doc 25 TO-02)
    "node_purge_receipt": "tools",  # ...the node purge's durable receipt schema (doc 34 D-01)
    "run_launcher_tools": "tools",  # ...its launch-PROPOSAL provider (same split)
    "run_command_adapter": "tools",  # ...the seam to the serve-owned command service
    "turn_mutation_fence": "tools",  # ...one assistant turn's durable mutation journal
    "sandbox": "runtime",
    "scorer_fidelity": "search",
    "schemas": "serve",
    "scope_actions": "serve",   # the paid ACTION protocol above that store (doc 25 SR-02)
    "scope_generate": "serve",   # the paid GENERATION protocol, the scope projections
                                 # and the source-probe cache `routers/reports.py`
                                 # shed (doc 25 SR-02)
    "scope_report": "serve",
    "scope_report_store": "serve",   # the durable store `routers/reports.py` shed (doc 25 SR-12)
    "scope_sources": "serve",
    "serve_prompts": "serve",   # UI-server prompt strings ("prompts" is taken by core/prompts.py)
    "server": "serve",
    "mirror_supervisor": "serve",
    "per_query_auto": "serve",
    "settings_store": "serve",
    "setup_identity": "core",   # run-start config_hash / setup manifest digests (doc 25 SE-01)
    "shell_tools": "tools",
    "span_index": "events",   # derived light span index behind the UI trace views (perf)
    "shared": "engine",     # cross-cluster Engine members (doc 25 ES-14)
    "signal_delivery": "engine",   # §1 signal-delivery registry (docs/14-agent-framework-mega-review)
    "skills": "tools",
    "speculation": "engine",  # durable speculative Card build queue and worker contracts
    "speculation_calibration": "search",
    "speculation_quality": "search",
    "seed_distance": "search",   # displacement from the lineage root, over node_diff's edit vocabulary
    "source_identity": "core",    # provenance/source-identity primitives (stdlib-only, used by core)
    "start_record": "serve",  # the durable run-START record protocol, de-closured (doc 25 SR-01)
    "strategist": "agents",
    "strategy": "engine",   # engine strategist-cadence mixin ("strategist" is taken by agents/strategist.py)
    "stuck": "agents",
    "surrogate": "search",
    "synthetic": "adapters",   # SyntheticTaskBase + PerturbResearcher, the five demo adapters'
                               # shared skeleton (doc 25 RA-06)
    "tasks": "adapters",
    "text": "core",              # the shared unicode word tokenizer (doc 25 EM-15)
    "timeseries": "adapters",
    "tool_loop": "agents",
    "toytask": "adapters",
    "trace_clear": "serve",      # durable write-ahead trace-clear state machine (doc 25 SR-03)
    "trace_append": "core",      # trusted spans.jsonl append-receipt contract
    "trace_files": "core",       # private trace-file identity + bounded physical-row boundary
    "trust_gate": "events",  # the ONE trust_gate_changed write policy, shared by its two surfaces
    "traceview": "events",
    "trajectory": "events",
    "event_reference": "events",   # the generated event reference (doc 52 row 30)
    "state_delta": "events",   # the SSE stream's delta frames: diff/apply over two folded payloads
    "tracing": "core",
    "train_monitor": "engine",   # per-eval observer + diagnostics + a separately switched early kill
    # Its pure halves, split out and re-exported by it (review 2026-09-22, ENG3-13 / doc 50 EM-06):
    # the log measurement, the kill/repair/arming gates, and which log is whose + its readers.
    "loss_trajectory": "engine",
    "monitor_gates": "engine",
    "eval_log_plan": "engine",
    "external_watch": "engine",   # live evaluation observations owned by an external coding agent
    "asha_monitor": "engine",    # per-eval ASHA live-curve rank watchdog (advisory rank + a kill switch)
    "triage": "engine",
    "repair_judgment": "engine",
    # The eval attempt loop's pure decisions: repair gate, triage verdict, answer ladder, terminal.
    "eval_attempt_rules": "engine",
    "widths": "engine",        # the live concurrency-width settling rule (doc 25 ES-09/EC-11)
    # The Engine members that APPLY that rule to a running run (review 2026-09-22, ENG1-04 step 1).
    "width_settling": "engine",
    # The run-start pins and the re-entry checks that read them back (ENG1-04 step 2).
    "reentry": "engine",
    # The run's one-time setup phase: `run_started`, provenance, the leakage stop (ENG1-04 step 3).
    "setup_phase": "engine",
    # The operator's forced steering served from its durable queues: fork, inject, forced ablation,
    # confirm (ENG1-04 step 4b).
    "forced_requests": "engine",
    # The Engine's pure-config knobs, declared once as descriptors over EngineOptions (ENG1-03 step 4).
    "knobs": "engine",
    "tui": "serve",
    "tui_api": "serve",
    "tui_format": "serve",
    "types": "events",
    "unified_agent": "agents",
    "uibuild": "serve",
    "validate": "core",
    "vectorstore": "tools",
    "verifier_routing": "trust",  # DR-04: the next step a memo's verification asks for
    "verifier": "trust",   # PART IV keystone-B §12 advisory verifier (offline/library)
    "verifier_tiebreak": "engine",  # R1-c calibrated-verifier metric tie-break mixin (doc 25 EC-09)
    "value_estimate": "engine",  # the LLM value estimate cadence (docs/BACKLOG.md §0.1 row 17)
    # The D8 memo-claim verifier. It was `trust/verify.py` — two letters from `trust/verifier.py`,
    # which is a DIFFERENT verifier (doc 25 CT-09). Both legacy spellings live in `_RENAMED` below,
    # because this map's contract is canonical-stem -> package and `verify` is no longer a stem.
    "memo_verify": "trust",
    "web": "tools",
    "workspace": "engine",
    "workspace_seed": "engine",  # shared eval/Developer candidate filesystem primitives
    "seed_archive": "engine",  # run-owned verified copied-base bytes
    "seed_receipt": "core",  # the ONE copied-base receipt -> seed-event binder (route, upstream, git)
    "comparability_rule": "core",  # the pure comparison RULE `engine/comparability.py` re-exports
    "concept_effects": "search",  # matched with/without concept contrasts (observational)
    "output_language": "core",  # the one prose-language directive for every model role
    "prose_locale": "core",  # Russian copy for server-authored English notices
    "seed_files": "serve",  # the recorded seed-archive file listing behind the seed-files route
    "assistant_monitor": "serve",  # scheduled chat turns' monitor controls
    "result_commentary": "serve",  # server-owned background result interpretations
    # Two modules share this stem (`harness/upstream_requests.py` is the client side); the flat alias
    # names the engine's retained-request reader.
    "upstream_requests": "engine",
    "scorer_boundary": "core",  # explicit operator files and same-read seed evidence
    "seed_base": "engine",  # immutable initial selection of a recorded run/bundle seed
    "bundle_bases": "engine",  # evidence-bound copied bases in reviewer bundles
    "write_tools": "tools",
    # Joined 2026-10-07 — seven of these landed without a row (the guard was red on master):
    "result_commentary": "serve",
    "concept_effects": "search",
    "seed_files": "serve",
    "output_language": "core",
    "prose_locale": "core",
    "assistant_monitor": "serve",
    "upstream_requests": "engine",
    "infra_probe": "runtime",  # the box before the candidate (incident 2026-10-06)
    "landlock_smoke": "engine",  # the GPU smoke under an allow-list, before landlock=enforce
    "admission_registry": "core",
    "lockbox": "core",
    "artifact_manifest": "core",
    "attempt_identity": "core",
    "gate_contract": "core",
    "runtime_build": "core",
    "invalidation": "events",
    "artifact_sync": "engine",  # the operator's copy-out of a finished node's workdir
    "upstream_board": "core",  # the one reading of the upstream lane's folded history (doc 73)
    "memo_questions": "serve",  # memo open questions projected onto the question board (2ab0db610)
    "report_history": "serve",  # the report's version history and its duplicate rule (doc 80 §11)
    "report_figures": "serve",  # report figures stored content-addressed beside the run (doc 80 §11)
    "track_lane": "engine",  # eval.tracks served by a live engine (doc 73 §1.4)
    "artifact_fence": "engine",  # a uses-consumer reads the artifact it was admitted with
    "artifact_ideas": "agents",  # Settings.researcher_artifacts: the Researcher's artifact schema
    "upstream_serve": "engine",  # the upstream lane served by a live engine (doc 73 §2.5)
    "upstream_hints": "engine",  # the advance notice to Developer sessions at work (doc 73 §4.2)
    "upstream_switch": "engine",  # the kill switch and its operator view outside /commands (doc 73 §4.3)
    "cli_hook": "agents",  # an external `claude` agent's notice hook (doc 73 §4.3)
    "upstream_author": "engine",  # the automated upstream author (doc 73 §2.5)
    "lease_supervisor": "runtime",  # Linux subreaper holding local GPU lease locks across CLI death (doc 88)
    "decision_power": "trust",  # cluster-paired decision power, MDE and TOST equivalence (doc 88)
}


class _CompatLoader(importlib.abc.Loader):
    """Loads `looplab.<old>` by importing its canonical module and aliasing it — the alias and
    the canonical name share ONE module object, so state and monkeypatching stay coherent."""

    def __init__(self, canonical: str):
        self._canonical = canonical
        self._canonical_spec = None

    def create_module(self, spec):
        # `module_from_spec` STAMPS the alias spec onto whatever we return, and we return the
        # canonical module itself — so importing `looplab.sandbox` used to leave
        # `looplab.runtime.sandbox.__spec__.name == "looplab.sandbox"`. Two things then broke:
        # `importlib.reload()` of the canonical module resolved back through THIS loader, whose
        # `exec_module` is a no-op (the reload silently did nothing), and anything reading
        # `__spec__.name` saw the wrong canonical identity. Remember the real spec here and put it
        # back in `exec_module`, which runs after the stamping.
        module = importlib.import_module(self._canonical)
        self._canonical_spec = getattr(module, "__spec__", None)
        return module

    def exec_module(self, module):  # already executed under its canonical name
        if self._canonical_spec is not None:
            module.__spec__ = self._canonical_spec


# RETIRED module paths, old FULL path -> canonical full path. `_LAYOUT` maps a canonical module STEM
# to its package and is what generates the flat pre-split aliases; this map is for a module that was
# RENAMED, where the old name is no longer a stem anywhere and both its old spellings have to keep
# resolving. Checked FIRST, so a retired name never falls through to a `_LAYOUT` lookup that would
# rebuild the path it used to live at.
#
# It routes through the same `_CompatLoader` as everything else, which is the whole point: old and
# new names are ONE module object. These modules are PATCH SEAMS — `engine/research_cadence.py`
# documents monkeypatching `looplab.trust.memo_verify.verify_memo` to intercept the live call — and a
# second module object would make every existing patch a silent no-op rather than an error.
_RENAMED = {
    # doc 25 CT-09: two verifiers whose names differed by two letters. `verify.py` was the D8
    # MEMO-claim verifier; `verifier.py` is the advisory criteria scorer and keeps its name. Both the
    # dotted path and the flat pre-split alias are retained.
    "looplab.trust.verify": "looplab.trust.memo_verify",
    "looplab.verify": "looplab.trust.memo_verify",
    # The speculation CUDA probe moved `agents/calibration.py` -> `core/calibration.py` (see the
    # `_LAYOUT` entry). A MOVE keeps the stem, so the flat `looplab.calibration` alias is generated
    # from `_LAYOUT` as before and only the DOTTED old path needs routing. It is routed here rather
    # than left behind as a re-exporting shim module for the reason this map exists: a shim is a
    # SECOND module object, and `tests/test_auto_extra_metrics.py` patches
    # `looplab.agents.calibration.engine_declared_extra_metric_keys` to prove the extra-metric
    # channel GRANT (`engine/eval_dispatch.py`, since 2026-08-14 — it was the sandbox until the
    # byte-prefix authentication was found forgeable) resolves the classifier through the probe's
    # own module on every call.
    "looplab.agents.calibration": "looplab.core.calibration",
}


class _CompatFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        renamed = _RENAMED.get(fullname)
        if renamed is not None:
            return importlib.util.spec_from_loader(fullname, _CompatLoader(renamed))
        prefix, _, name = fullname.partition(".")
        if prefix != "looplab" or not name or "." in name:
            return None
        sub = _LAYOUT.get(name)
        if sub is None:
            return None
        return importlib.util.spec_from_loader(fullname, _CompatLoader(f"looplab.{sub}.{name}"))


sys.meta_path.append(_CompatFinder())
