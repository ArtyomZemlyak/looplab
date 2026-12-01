"""Central registry of event-type names (the run log's vocabulary).

Every event appended to a run's ``events.jsonl`` (via ``EventStore.append``) carries one of
the type strings below. Emission sites and ``replay.fold`` should reference these constants
instead of raw literals — unknown event types are deliberately ignored by the fold
(forward compat), so a typo'd event name silently no-ops; the constants (plus the guard
test ``tests/test_event_types.py``) make that a hard error instead.

Event-schema evolution rules (the contract ``replay.fold`` and every reader rely on):

* **Additive-only data fields.** An event's ``data`` dict may gain new keys over time, but
  existing keys never change meaning or type. Readers supply defaults (``d.get(...)``) so
  old logs — missing the newer fields — fold byte-identically (e.g. ``holdout_select``
  absent -> False -> legacy best-selection).
* **The fold is pure and deterministic.** ``replay.fold`` is the only producer of
  ``RunState``: no I/O, no LLM calls, no wall-clock — resume = re-fold the log. Decisions
  that involved an LLM (e.g. ``strategy_decision``) are *recorded* so replay rebuilds the
  state without re-invoking anything.
* **Unknown logical event types are ignored** by the fold (forward compatibility once a reader has
  decoded the physical record). This does not promise downgrade compatibility for the on-disk grammar:
  ``append_many`` stores a versioned batch envelope that pre-batch readers discard as one unknown row.
* **Duplicate terminal events are idempotent** (first-terminal pattern): only a node's
  FIRST terminal event (``node_evaluated``/``node_failed``) contributes its eval time, so a
  corrupt/double-folded log can't inflate budgets or make the fold order-dependent.
* **Fulfillment gates** for operator requests use ``<x>_requests`` / ``<x>s_done`` counter
  pairs (``fork``/``fork_done``, ``inject_node``/``inject_done``, ``deep_research``/
  ``research_completed(served_manual)``): the engine serves ``len(requests) - done``
  outstanding items, so a resume never re-serves an already-fulfilled request.
* **Envelope versioning:** ordinary ``Event.v`` is written as 1 and is not yet migrated by fold.
  Batch-envelope and nested member versions are decoded strictly as v1 by the event-store reader.

How to add an event type:

1. Add an ``EV_<UPPER_SNAKE> = "<lower_snake>"`` constant in the right section below
   (``ALL_EVENT_TYPES`` picks it up automatically).
2. Emit it via ``store.append(EV_..., {...})`` using the constant.
3. If it must affect ``RunState``, handle it in ``replay.fold`` (deterministically, with
   defaults for old logs); otherwise it is a diagnostic/sidecar event and the fold ignores
   it by design.
4. Never rename or reuse an existing value — old logs must keep folding identically.
"""
from __future__ import annotations

from dataclasses import dataclass

# --- DOMAIN events folded into RunState by `replay.fold`. The engine owns domain reduction and
#     effects; authenticated server/CLI paths may append explicitly allow-listed control intents or
#     receipts through EventStore serialization. Route every new non-engine append through the protocol's
#     allow-list and generation/authorization boundary instead of creating an ad-hoc writer. ---
EV_RUN_STARTED = "run_started"
# Emitted at the START of building a node — BEFORE the Researcher/Developer run — so the UI can show the
# node the instant work begins on it (its live agent-trace streams in) instead of only after the minutes-
# long dev session ends with node_created. A TRANSIENT marker (folds to st.building, NOT st.nodes) so it
# never affects node-id allocation or resume: node_created clears it and adds the real node.
EV_NODE_BUILDING = "node_building"
EV_NODE_CREATED = "node_created"
# The DURABLE eval-START boundary for one exact node lifecycle, appended at the dispatch decision by
# the MAIN task (`engine/speculation.py::_run_card_session`'s admission, with `_evaluate` as the
# funnel backstop for recovery/direct callers). Every engine-created lifecycle promises this row so
# the public read model can prove the difference between waiting for an evaluation slot and owning
# the evaluator. The speculative attempt-zero subset additionally uses it to decide whether a budget
# slot can be REFUNDED (see `search/card_selection.py`). It exists because the log
# otherwise records evaluation cost only at the TERMINAL (`events/replay.py::_charge_terminal_cost`)
# and stage rows are appended inside the terminal's own write-lock block: a process killed 40 minutes
# into a training run therefore left a node byte-indistinguishable from one that was never dispatched,
# and the resumed process — whose in-memory `eval_inflight` set is empty — refunded its slot. Presence
# of this row is proof evaluation was admitted; ABSENCE is only evidence for a lifecycle whose
# node_created carries `eval_start_boundary`, which is the writer's own promise that it would have
# appended one. Data: {"node_id", "generation"}. Folded durably to `Node.eval_started` and, for the
# current engine owner, to `Node.eval_activity_started`. Same-owner duplicates are no-ops; a strict
# owner handoff clears only the live half so re-admission can append again, while node_reset clears
# both with the abandoned lifecycle.
EV_NODE_EVAL_STARTED = "node_eval_started"
EV_NODE_EVALUATED = "node_evaluated"
EV_NODE_FAILED = "node_failed"
EV_NODE_REPAIRED = "node_repaired"
# Append-only node delete (§6.3): logically removes a node + its descendant subtree instead of
# physically rewriting events.jsonl (which broke append-only semantics and could leave
# parent/chosen/archive references stale). Data: {"node_ids": [subtree ids]} — the writer computes
# the whole subtree so the fold stays a pure set op. Folded: marks each node tombstoned (kept in
# st.nodes, excluded from selection). Written offline by the machine-runs boss tool while the engine
# is stopped (delete refuses on a live run); irreversible physical purge is a separate explicit
# compaction, never an ordinary domain command.
# THE RECORD REPAIRED IN PLACE, for nodes whose evaluation predates `metric_provenance.
# applied_params` (merged 2026-08-20). Those rows keep the PROPOSAL — `Idea.params` — and every
# reader downstream presents it as the parameters that ran. Under `params_style: "none"` the engine
# applies nothing and the Developer realises the idea by EDITING THE REPO, so the two legitimately
# differ: measured over every run on disk, 41 of 457 comparisons (9.0%), 18 of them on nodes that
# produced a metric. The e5 champion at 0.793426 is recorded as batch 8192 / 15 epochs and ran
# batch 512 / 3 epochs — and that record is what put 8192 into the v3 task goal, which then died
# with three nodes and no metric.
#
# APPEND-ONLY, like `node_tombstoned` above and `concept_aliases.jsonl` beside it: nothing rewrites
# a historical row. The fold applies this at READ time and ONLY where the node has no applied-params
# record of its own — a live record always wins, so a backfill can never overwrite a measurement
# the engine made while the eval was running. Re-running the backfill is therefore idempotent by
# construction rather than by a check.
#
# Data: {"node_id", "generation", "applied_params" | null, "unrecoverable": str, "read_at": float,
#        "workdir_digest": str}. `applied_params: null` WITH an `unrecoverable` reason is a real
# answer and is folded as one — "the workdir is gone, so what ran cannot be recovered" is the honest
# record, and it is exactly the row that must not be mistaken for "the proposal is what ran".
EV_APPLIED_PARAMS_BACKFILLED = "applied_params_backfilled"
EV_SCORE_METRICS_BACKFILLED = "score_metrics_backfilled"
EV_NODE_TOMBSTONED = "node_tombstoned"
EV_CONFIRM_EVAL = "confirm_eval"
EV_NODE_CONFIRMED = "node_confirmed"
# THE EVAL NOISE FLOOR (doc 52 row 11), under `Settings.eval_noise_seeds` (0 = off, the default).
# `eval_noise_seed` is ONE repeat of one candidate's evaluation, seeds 0..N-1, at the declared
# profile whose protocol its own number was recorded on (`noise_floor.py::_noise_probe_profile`),
# else its `idea.eval_profile` or the Strategist's fidelity AT THE PROBE — which need not be that
# ruler, so each row records the one that ran (`protocol_profile`). The summary,
# `eval_noise_floor`, carries the metrics, their mean, the sample std and `sem`, the exact quantity
# `trust/gate.py::one_se_better` compares a margin against. Both are FOLDED, and each carries what
# the other cannot: the per-seed rows are the resume memo (a crashed pass re-runs only the seeds it
# has not paid for) and the summary row is the pass's completion gate, so a finished pass is never
# bought twice. Neither is a node TERMINAL — invariant #2 is about `node_evaluated`/`node_failed`,
# and a repeated evaluation that minted a second one would make the same node win twice. Nothing
# that decides reads either.
EV_EVAL_NOISE_SEED = "eval_noise_seed"
EV_EVAL_NOISE_FLOOR = "eval_noise_floor"
EV_HOLDOUT_EVALUATED = "holdout_evaluated"
EV_AGENT_VALIDATED = "agent_validated"
EV_DATA_PROFILED = "data_profiled"
EV_DATA_PROVENANCE = "data_provenance"
EV_HOST_GRADING = "host_grading"
EV_DATA_LEAKAGE = "data_leakage"
# The deterministic distribution-shift RECORD (docs/BACKLOG.md §15): how far the deployment sample
# the task declares is from the training one, column by column. DIAGNOSTIC on purpose and not merely
# fold-ignored — shift is the normal case on a real task, so nothing selects, gates or caveats on it,
# and no reader may key on its position (`trust/drift.py` has the account).
EV_DATA_SHIFT = "data_shift"
EV_APPROVAL_REQUESTED = "approval_requested"
EV_SPEC_PROPOSED = "spec_proposed"
EV_SPEC_APPROVAL_REQUESTED = "spec_approval_requested"
EV_SPEC_DRIFT = "spec_drift"
EV_WORKSPACE_CHANGED = "workspace_changed"
# The TASK a re-entry reads differs from the last one recorded — the run's start or the previous row
# (doc 69 69.19):
# DIAGNOSTIC — recorded, never refused, and read by nothing that decides (`engine/reentry.py`).
EV_TASK_CHANGED = "task_changed"
EV_ENV_CHANGED = "env_changed"           # P0-5: the Python/lib environment differs from run start (resume)
EV_DIVERSITY_ARCHIVE = "diversity_archive"
# Breadth read-model recorded at the strategist cadence (narrowing curve). The fold handler never
# selects a node from it, but a live Strategist can consume it and change later search policy. Folded
# so the at_node gate makes resume idempotent and the UI/replay can plot coverage over time.
# See looplab/search/coverage.py.
EV_COVERAGE_SNAPSHOT = "coverage_snapshot"
# PART IV D5/D7 (§21.11/§21.8, Phase 2a): concept-graph coverage + uncovered-region snapshot recorded
# at the `concept_retag_every` cadence (via `_should_consult_concepts`, not `strategist_every`) when
# `concept_pivot` is on. The fold handler is selection-neutral, while
# the live "0 coverage in {X} — go there" directive can steer future candidate generation; folded
# (at_node gate) exactly like coverage_snapshot.
# Produced ONCE per cadence (agentic build when a reflect client is wired -> universal, any task, derived
# importance; heuristic+skeleton fallback otherwise) and RECORDED; fold only READS it, so replay preserves
# the recorded snapshot deterministically. See looplab/search/concept_graph.py.
EV_CONCEPT_COVERAGE_SNAPSHOT = "concept_coverage_snapshot"
# PART IV D5 (§21.16, Phase 2c): the LLM tagger's RAW concept ids for ONE experiment node, recorded the
# first time that node is tagged so later strategist cadences REUSE it instead of re-tagging the whole
# history (turns per-run tagging from ~O(nodes x cadences) LLM calls into ~O(nodes)). Node-scoped and
# STABLE (a node's raw tags don't change once assigned; consolidation/coverage are re-derived cheaply and
# purely each cadence). Recorded only when `concept_pivot` is on; additive, reader-defaulted; folds into
# RunState.node_concepts. See looplab/search/concept_graph.py::tag_nodes_llm (known_tags).
EV_NODE_CONCEPTS = "node_concepts"
# PART V (B): the RUN's BASE concept set — the common technologies every node uses unless it authors a
# delta otherwise. Set once (typically at a run-start preliminary stage) and may be re-set; folds to
# RunState.run_base_concepts (last-write-wins). Additive, reader-defaulted; absent -> nodes author full
# sets as before. `Idea.concept_mode="delta"` is the explicit per-node discriminator (empty lists still
# inherit); the base + per-node deltas are materialized topologically in a fold post-pass.
EV_RUN_CONCEPTS = "run_concepts"
# PART IV D4 (§21.18 HT): the LLM tagger's concept ids for ONE hypothesis on the board, recorded the first
# time it is tagged so later cadences REUSE it (incremental, ~O(hypotheses) not per-cadence) — the agentic
# replacement for the `tag_text` alias heuristic in taxonomy dedup. Hypothesis-scoped (keyed by the
# statement-slug id); recorded only when `concept_pivot` is on; additive, reader-defaulted; folds into
# RunState.hypothesis_concepts. See looplab/search/concept_graph.py::tag_text_llm.
EV_HYPOTHESIS_CONCEPTS = "hypothesis_concepts"
# PART IV D5 (§21.18 B3): the concept-vocabulary consolidation rename map (raw_id -> canonical_id) decided
# by the LLM, recorded so LATER cadences REUSE the decisions instead of re-deciding them (LLM-nondeterministic
# -> flapping coverage + B1 churn). Fixing known renames makes the vocabulary a STABLE coordinate system and
# only new concepts are consolidated. Recorded only when `concept_pivot` is on; additive, reader-defaulted;
# folds (accumulated) into RunState.concept_consolidation. See looplab/search/concept_graph.py.
EV_CONCEPT_CONSOLIDATION = "concept_consolidation"
# PART IV concept-edge substrate: a typed concept-graph edge (src, rel, dst) with provenance + confidence.
# Makes hierarchy a swappable PROJECTION ("any concept can be an axis") instead of the fixed id-prefix
# tree. Emitted from the strategist cadence (asserted is_a/uses from the graph + evidenced co_occurs mined
# from node_concepts). Additive + reader-defaulted (empty edge set -> project_hierarchy falls back to the
# is_a-from-path tree, byte-identical to today). Folds COMMUTATIVELY into RunState.concept_edges
# (max-confidence-wins keyed on the triple -> order-tolerant). See looplab/search/concept_graph.py.
# The themes->concepts series is now documented in the same layer it ships: docs/guide/concepts.md
# covers authored concepts / concept_edge / lenses / the GET /concepts endpoint / the two views,
# docs/infographic/agent-architecture.html carries the concept-substrate block, and docs/guide/ui.md
# marks the legacy theme grouping/filter as the empty-on-concept-runs bridge it now is.
EV_CONCEPT_EDGE = "concept_edge"
EV_LLM_COST = "llm_cost"
EV_LLM_USAGE = "llm_usage"  # durable sanitized provider-call delta; folded cumulatively
EV_ABLATE = "ablate"
EV_POLICY_DECISION = "policy_decision"
EV_STRATEGY_DECISION = "strategy_decision"
# THE PLAN ARTIFACT (doc 52 row 18; doc 10 P2 / doc 11 D13): the run's budget allocation across
# phases with an ENDGAME RESERVE the dispatcher honours — `engine/plan.py`. FOLDED (`RunState.plan`),
# written by the main task at the first creation boundary and re-cut on a live `max_nodes` change
# or a hard stall. The endgame used to be a Strategist consult at 80 % of the node budget that could
# never fire (the consult is cadenced); the plan is the durable rule the reserve is read from.
EV_PLAN = "plan"
EV_HYPOTHESIS_RANKED = "hypothesis_ranked"   # FOREAGENT board prioritization: order + confidence + trace
EV_RUNG_PROMOTED = "rung_promoted"
EV_AGENT_DECISION = "agent_decision"
EV_REWARD_HACK_SUSPECTED = "reward_hack_suspected"
# THE OTHER HALF OF THE ROW ABOVE, and the reason it had to become an event rather than a nicer
# comment: `reward_hack_suspected` is written only WHEN SOMETHING IS FOUND, so a run in which every
# node was scanned and came back clean is byte-identical to a run in which the scan call was deleted
# — measured 2026-08-05, when deleting both `sigs +=` lines in `engine/evaluate.py` left 117 trust
# tests green. `trust_scan` is appended for EVERY evaluated node, hit or no hit, and says what was
# scanned (`code_digest`, the same subject digest the flagged row publishes), WHICH detectors ran,
# and how many findings came back. Never what they read: the flagged row already carries the detail,
# and a receipt quoting candidate text would be a second copy of the artifact inside the audit trail.
# DIAGNOSTIC on purpose — the fold ignores it, so no selection can move, and `_proposal_authority_seq`
# excludes DIAGNOSTIC_EVENTS wholesale so a per-node receipt cannot lose a reservation's CAS.
# (That fence stopped spanning a paid proposal on 2026-08-20 — see
# `engine/card_reservation.py::_proposal_receipt_fence` — so what the exclusion buys here is a
# retry, not a Developer call. `trust_scan` was inside 52 of the 56 windows the old one discarded.)
# The reader-side default lives in `trust/scan_receipt.py` and is the load-bearing half: a node with
# no receipt reads `unknown`, NEVER `clean` — which is the inversion this event exists to prevent.
EV_METRIC_BEHAVIOR_SCAN = "metric_behavior_scan"  # folded advisory projection; no score or launch authority
EV_TRUST_SCAN = "trust_scan"
EV_NOVELTY_REJECTED = "novelty_rejected"
# PART IV D3 (§21.4, Phase 2b): the LIVE novelty gate GRADED a proposal over the concept graph and
# ALLOWED it despite a concept overlap the flat dedup gate would have rejected — a level-4 "same
# direction, different implementation" or a level-5 "re-opens a wrongly-abandoned failed direction".
# Behavioral admission receipt: the allow short-circuits the flat novelty gate, then folds onto the Card
# novelty signal and can steer which candidate is built. It never directly re-ranks evaluated metrics.
# Recorded only when `graded_novelty` is on; additive/reader-defaulted. See search/graded_novelty.py.
EV_NOVELTY_GRADED = "novelty_graded"
# PART IV cross-run Step 2 (§21.20): the proposed idea's concept(s) were tried in a SIMILAR earlier run
# (loaded from the cross-run ConceptCapsuleStore). Audit-only, recorded only when `cross_run_concepts`
# is on; SURFACES the prior outcome, never rejects. Additive, reader-defaulted; folds into
# RunState.cross_run_priors. See looplab/engine/novelty.py + looplab/engine/memory.py.
EV_CROSS_RUN_PRIOR = "cross_run_prior"
# R1-c: a calibrated §12-verifier soundness score in [0,1] for a node's REALIZED result, computed live
# by the engine (an LLM output can't live in the deterministic fold) and frozen here. Generation-scoped
# and read ONLY as a metric-tie-break in best-selection (never overrides ground truth, §21.7). Additive;
# folds into Node.verifier_score. New writers bind the score to a deterministic `evidence_digest`; replay
# drops a mismatched revision and invalidates a score when confirm/holdout evidence changes. Emitted only
# when `select_verifier` is on. See trust/verifier.py.
EV_NODE_VERIFIED = "node_verified"
# Versioned all-or-nothing verifier treatment for one complete selector tie component. Replay validates
# every member/generation/evidence digest before publishing any score; legacy per-node events remain readable.
EV_VERIFIER_GROUP_SCORED = "verifier_group_scored"
# docs/BACKLOG.md §0.1 row 17: the LLM VALUE ESTIMATE for one node's branch, in [0, 1] — how much a
# model thinks expanding that lineage still has left, computed live by `engine/value_estimate.py`
# (an LLM output can't live in the deterministic fold) and frozen here so a replay picks the same
# nodes. Generation-scoped exactly like `node_verified`; folds into `Node.value_prior` and is read
# ONLY by `MCTSPolicy` as a decaying adjustment to the UCB1 value term — never by champion
# selection. Emitted only when `mcts_value_weight` > 0. Additive, reader-defaulted.
EV_NODE_VALUE_ESTIMATED = "node_value_estimated"
EV_PROXY_SCORED = "proxy_scored"
EV_BEST_CONFIRMED = "best_confirmed"
EV_RUN_FINISHED = "run_finished"
# Durable completion of the post-run wrap-up for one accepted run_finished sequence. A process may
# crash after run_finished but before budget/archive/case/reflection; resume retries until this marker
# names the current finish seq. A reopened/new finish gets a new seq and therefore a fresh wrap-up.
EV_FINALIZATION_FINISHED = "finalization_finished"
EV_FORK_DONE = "fork_done"               # fulfillment gate for `fork` requests
EV_INJECT_DONE = "inject_done"           # fulfillment gate for `inject_node` requests
EV_RESEARCH_COMPLETED = "research_completed"   # memo sidecar + gate for `deep_research`
# Paid-attempt receipt for ONE Deep-Research step, appended BEFORE the provider call. The memo only
# becomes durable at `research_completed`, so a kill in between used to leave every trigger gate
# (manual counter / at_node cadence / strategist) still outstanding and resume paid for the same
# think twice. This receipt advances those gates on the ATTEMPT; `research_completed` carries the
# same `attempt_id` back so a completed attempt is not counted as still outstanding.
EV_RESEARCH_ATTEMPTED = "research_attempted"
# The papers a Deep-Research pass actually READ (doc 52 row 16; doc 51's
# `retrieved-literature-is-never-durable`): `{memo_id, at_node, items:[{id, title,
# abstract_sha256, abstract_chars, query, tool}]}`, appended by `_record_deep_research` right after
# the memo, from the same gated writer. FOLDED into `RunState.literature` and selection-neutral —
# nothing but the record reads it — so it sits in `BACKGROUND_APPENDABLE` beside the memo.
EV_LITERATURE_RETRIEVED = "literature_retrieved"
EV_LESSONS_DISTILLED = "lessons_distilled"
EV_LESSONS_REFRESHED = "lessons_refreshed"
EV_REPORT_GENERATED = "report_generated"
EV_CONFIRM_DONE = "confirm_done"         # fulfillment gate for `force_confirm` requests
# P1-1 recoverable-intent kernel for the resume/spawn handoff. A spawner records a DURABLE
# `resume_requested` intent BEFORE spawning the detached engine (so a spawn that crashes before the
# engine runs isn't lost); the engine appends `resume_served` once it has ACQUIRED the singleton lock
# and is about to drive the loop. The pair is a seq-gated fulfillment (like fork/inject): a request
# whose seq is newer than the last serve is an UNFULFILLED (zombie) resume that the on-load reconciler
# re-spawns — idempotent because a second engine no-ops on the lock. resume_served is engine-written.
# A replacement CLI additionally stamps ``engine_owner_boundary: true``; a live loop can acknowledge
# a redundant request without that marker, so only the strict form resets current eval activity.
EV_RESUME_SERVED = "resume_served"

# --- CONTROL events (live operator/UI intents appended to the same log; the engine reads
#     the folded intent and writes the matching DOMAIN effect — see CONTROL_EVENTS in
#     serve/protocol.py, which is the authority CLAUDE.md names (serve/server.py only re-imports
#     it to keep the historical import path alive), and the control section of `replay.fold`). ---
EV_RUN_ABORT = "run_abort"
EV_PAUSE = "pause"
# The `reason` of the pause an EXTERNAL run's engine writes at its terminal gate when its finish
# obligations (report, reviews, pending nodes) are due (`engine/orchestrator.py`) — a budget stop in
# disguise, and the one stop a budget extension still lifts (`serve/protocol.py::waits_for_resume`).
PAUSE_REASON_EXTERNAL_OBLIGATIONS = "external_finish_obligations_due"
# Server-owned pause-and-resume handoff. Unlike a client-side ``pause`` then ``resume`` saga, this
# ONE durable intent both freezes the current owner and leaves an unfulfilled resume watermark. The
# command worker (or startup reconciler after a crash/restart) launches a replacement only after the
# old singleton owner exits; ``resume_served`` is the exact completion boundary.
EV_RESTART = "restart"
EV_RESUME = "resume"
EV_NODE_ABORT = "node_abort"
EV_NODE_RESET = "node_reset"      # re-run an EXISTING node in place from a stage (propose|implement|
#                                   eval, or any eval-pipeline stage name — train, data_prep, …)
# stage_finished is ENGINE-WRITTEN (engine/evaluate.py) and FOLDED (replay.py, into Node.stages); it
# is NOT in serve/protocol.py::CONTROL_EVENTS, so the UI may not append it. Filed in this section
# only for proximity to the other eval-progress rows — same caveat as
# foresight_selected/hypothesis_merged/the card ledger above.
EV_STAGE_FINISHED = "stage_finished"   # one stage of a multi-stage eval pipeline finished (name, status)
EV_BUDGET_EXTEND = "budget_extend"
EV_HINT = "hint"
EV_SET_STRATEGY = "set_strategy"
# doc 68 68.2: an operator makes a DECLARED extra metric the objective every node is ranked by
# (`key: null` = the task's own metric again) — folded (`events/replay.py::_on_metric_retarget`)
# instead of a hand-edited `node_evaluated.metric`, with the history of objectives kept.
EV_METRIC_RETARGET = "metric_retarget"
EV_FORCE_CONFIRM = "force_confirm"
EV_FORCE_ABLATE = "force_ablate"
EV_FORK = "fork"
EV_INJECT_NODE = "inject_node"
EV_DEEP_RESEARCH = "deep_research"
EV_ANNOTATION = "annotation"
# Event-sourced collaboration.  ``annotation`` remains the immutable legacy note event; modern
# writers use the versioned comment lifecycle below so edits/resolution retain an auditable history.
EV_COMMENT_CREATED = "comment_created"
EV_COMMENT_EDITED = "comment_edited"
EV_COMMENT_RESOLUTION_CHANGED = "comment_resolution_changed"
# PART V Phase 2b: an operator manually re-tags ONE node's concepts (command-only, generation-fenced like
# comments). Folded to node_concepts + operator provenance; the classifier re-tag cadence must not clobber it.
EV_CONCEPT_TAG_EDITED = "concept_tag_edited"
EV_PROMOTE = "promote"
EV_APPROVAL_GRANTED = "approval_granted"
EV_SPEC_APPROVED = "spec_approved"
EV_HYPOTHESIS_ADDED = "hypothesis_added"       # also engine-written after deep research
EV_HYPOTHESIS_UPDATED = "hypothesis_updated"
EV_CLAIM_REVIEWED = "claim_reviewed"  # explicit logical premises and authored evidence interpretation
EV_HYPOTHESIS_MERGED = "hypothesis_merged"     # engine-written: fold alias hypotheses into a canonical
EV_HYPOTHESIS_MERGE_REVIEWED = "hypothesis_merge_reviewed"  # external board review; diagnostic
# Durable Card ledger — a work-item projection beside the thin hypothesis-direction board. It never
# directly selects the metric champion; the opt-in Card queue consumes folded `selection_ready` rows to
# choose candidate actions. Main-task-written; NONE
# are BACKGROUND_APPENDABLE (a monotonic card_id cannot be background-minted — docs/23 decision 29).
EV_CARD_ADDED = "card_added"                    # id + immutable action/ownership receipt (+ later enrich)
EV_CARD_MERGED = "card_merged"                  # fold alias cards into a canonical (mirrors hypothesis_merged)
EV_CARD_AUTO_DROPPED = "card_auto_dropped"      # engine lifecycle effect: reason + dropped_by=engine
EV_CARD_ENRICHED = "card_enriched"              # Layer 1b: novelty/cross-run/footprint delta (last-write-by-seq)
EV_CARD_RANKED = "card_ranked"                  # Layer 1b: board priority order (mirrors hypothesis_ranked)
# Layer 6 operator controls. These are generation-fenced, server-stamped command intents; they fold
# into dedicated override maps and are overlaid after every engine/Strategist projection.  Old logs may
# contain engine-authored ``card_dropped`` rows; replay keeps that format readable, but new domain writers
# use ``card_auto_dropped`` so command and progress consumers can classify new rows by type alone.
EV_CARD_REPRIORITIZED = "card_reprioritized"
EV_CARD_EDITED = "card_edited"
EV_CARD_RESOURCE_PINNED = "card_resource_pinned"
EV_CARD_DROPPED = "card_dropped"                # explicit operator stop intent (server-stamped)
# THE COUNTERPART A DROP NEVER HAD. `cards_dropped` is an ACCUMULATING list and nothing removed an
# entry, so an operator stop was TERMINAL — the card stayed visible in the `dropped` lane, was
# `actionable=False`, and no event in the vocabulary could put it back. The operator asked for a
# reopen and the vocabulary did not contain one.
#
# Resolution is LAST RECEIPT WINS by `_event_index`, so drop/reopen/drop is expressible and replay
# gives the same answer every time. The drop receipt is NOT deleted: the log is append-only and who
# stopped a line of work and why is history a reopen must not erase — the same rule
# `Card.discarded_nodes` keeps for nodes that never ran.
EV_CARD_REOPENED = "card_reopened"              # explicit operator resume intent (server-stamped)
# THE CORRECTION PATH THE RESEARCH-LINEAGE EDGE NEVER HAD (`core/cards.py::Card.parent_card_id`).
# An experiment reaches a research question only through `parent_card_id`, which is authored at
# proposal time — and every operator-INJECTED env names none (measured on
# `minionerec-backbones-v11`: 3 of 45 experiments filed, 39 of them operator injects). The operator
# files one card under one question (or un-files it with `parent_card_id: null`), server-stamped,
# folded LAST WRITE WINS per card and overlaid with the other operator controls, so it is the
# operator's decision on the record — never a guess the fold makes. A log without one folds as before.
EV_CARD_FILED = "card_filed"                    # explicit operator filing intent (server-stamped)
# Layer 5's request/done execution ledger. Both are folded and main-task-only: the request is the
# durable selection+compute gate; done advances it after commit or an explicit producer-failure give-up.
EV_CARD_BUILD_REQUESTED = "card_build_requested"
EV_CARD_BUILD_DONE = "card_build_done"
# Paid-attempt receipt for ONE producer run against a request head. The request identifies LOGICAL
# work (this Card, this generation) and survives a kill, but a kill after the provider accepted the
# call and before the process-local result existed left the head open with no evidence that anything
# was already paid for — recovery just started another producer. This receipt is appended before the
# producer starts, so an unreconciled prior attempt is visible on resume and its head is quarantined
# instead of silently re-issued.
EV_CARD_BUILD_ATTEMPTED = "card_build_attempted"
# AUTO speculation depth RE-RESOLVING mid-run, from evidence the run measured about itself. FOLDED,
# main-task-only, and the reason it is an event rather than a process-local decision is engine
# invariant #3: the resolved depth IS the run's search treatment, so a change to it that only lived
# in memory would make a resume continue under a treatment its own log never recorded — the exact
# defect 5f86626d fixed for the concurrency widths.
#
# THE PAYLOAD MUST MAKE THE NEW DEPTH A FUNCTION OF THE LOG, NOT OF THE BOX. It carries the resolved
# integer AND the evidence it was derived from, so `replay.fold` READS the outcome and never
# re-measures anything: a resume on a different host reproduces the same treatment.
#
# The fold applies it as a MINIMUM (a one-way ratchet DOWN), which is what makes it order-tolerant
# and idempotent under invariant #5 — several rows in any order, or the same row twice, settle to the
# same depth. Absent on every pre-existing log, where the reader-side default is simply the depth
# `run_started` pinned, so old runs behave exactly as before.
EV_SPECULATION_DEPTH_SETTLED = "speculation_depth_settled"
# docs/29 F1 — the run's concurrency WIDTH, RE-PINNED mid-run from what the research proposed.
# `run_started` pins the width the run launched at, and that pin is load-bearing for replay: a resume
# on a different box continues the run's own treatment instead of re-deriving one off the new
# hardware (invariant #6). So a width derived from the PROPOSALS cannot be a per-turn recomputation —
# there has to be a durable row saying the run changed treatment, and this is it.
#
# ENGINE-APPENDED, and deliberately NOT `budget_extend`, which is the shape docs/29 F1 pointed at.
# Four reasons, each of which is a defect rather than a preference:
#   * `budget_extend` is a CONTROL event (`serve/protocol.py::CONTROL_EVENTS`), i.e. a HUMAN intent
#     the UI/CLI author. `_repin_settled_widths` stands aside on any axis a control event has taken
#     over — so the engine's own first repin would permanently disable the re-entry refusal that
#     invariant #6 rests on, for the operator too.
#   * it folds into `state.budget_overrides`, which `_apply_control_overrides` re-applies every turn.
#     Engine and operator writing the same cell leaves no way to say the human's number outranks the
#     research's, which is the precedence this feature needs.
#   * `_apply_control_overrides` RAISES on any non-empty `budget_overrides` during a speculation
#     calibration run — an engine-authored one would hard-crash the calibration lane.
#   * `search/speculation_quality.py::_FORBIDDEN_CALIBRATION_LIFECYCLE_EVENTS` contains
#     `budget_extend`, so writing one would silently disqualify every run as calibration evidence.
#
# The fold is LAST-WRITE-WINS into fields of its OWN (`eval_parallel_settled`/`llm_parallel_settled`),
# never onto `run_started`'s pins, which is what keeps it order-tolerant against `run_started` itself
# (invariant #5) — the exact defect `_on_speculation_depth_settled`'s own comment records. Unlike the
# depth ratchet this is TWO-WAY: proposals narrow the run when they declare wide footprints and widen
# it back when they stop, so a minimum would be wrong. Absent on every pre-existing log, where the
# reader-side default is `None` = "the run never repinned" = the `run_started` pin, unchanged.
EV_RUN_WIDTH_SETTLED = "run_width_settled"
EV_RUN_REOPENED = "run_reopened"
# Offline owner operation: the directory moved, while run_uid and all launch authority stay unchanged.
EV_RUN_RELOCATED = "run_relocated"
EV_RESUME_REQUESTED = "resume_requested"   # P1-1: durable resume intent, appended pre-spawn
EV_TRUST_GATE_CHANGED = "trust_gate_changed"   # server config edit; folded last-write-wins
# Predict-before-execute pick among K ideas / N code candidates. FOLDED into RunState.foresight_selected
# without re-ranking evaluated nodes, so the world model can be primed with its own calibration track
# and change later pre-execution picks. Kept above the "NOT folded" divider because the fold reads it.
EV_FORESIGHT_SELECTED = "foresight_selected"

# --- DIAGNOSTIC / SIDECAR events (deliberately NOT folded — `replay.fold` ignores them
#     (forward compat); they exist for the live activity feed / audit trail only). ---
EV_LOG_REPAIRED = "log_repaired"                # operator `repair-log`: provenance of a mid-file
#                                                 divergence recovery (backup + truncate boundary)
EV_REFLECTION_NOTE = "reflection_note"          # run-end LLM distillation: causal note + lessons + auto-skills
# The MID-RUN half of the M4 skill promotion (BACKLOG §0.17). Diagnostic like `reflection_note` and
# for the same reason — nothing the fold decides reads it — but it is a GATE as well as a receipt:
# `engine/lessons.py::maybe_promote_skills` reads its `at_node` for the cadence and its `promoted` pairs
# for "which cards this run has already paid for", so a resume promotes nothing twice (invariant 3).
# Main-task only, like every other cadence write.
EV_SKILLS_PROMOTED = "skills_promoted"
EV_LESSONS_RECONCILED = "lessons_reconciled"    # a node re-eval changed an outcome → this run's lessons
#                                                 citing it were retired + re-derived from the corrected state
EV_COMMAND_ACK = "command_ack"                  # engine folded a server command intent (causal ack)
EV_FINALIZE_STEP = "finalize_step"              # one logical finalize's replay-safe step gate
EV_REPORT_REFRESH_STARTED = "report_refresh_started"  # durable paid-work/idempotency claim
EV_REPORT_REFRESH_FAILED = "report_refresh_failed"    # sanitized terminal receipt; no report written
EV_REPORT_REVIEW_STARTED = "report_review_started"    # optional paid independent-context review claim
EV_REPORT_REVIEW_COMPLETED = "report_review_completed"  # advisory review; never folded authority
EV_REPORT_REVIEW_FAILED = "report_review_failed"      # sanitized paid-review terminal
EV_CONCEPT_LENS_STARTED = "concept_lens_started"      # durable paid projection/idempotency claim
EV_CONCEPT_LENS_COMPLETED = "concept_lens_completed"  # validated spec or authoritative decline
EV_CONCEPT_LENS_FAILED = "concept_lens_failed"        # retry-safe pre-provider terminal failure
EV_SETUP_STARTED = "setup_started"
EV_SETUP_STEP = "setup_step"
# The SETUP phase's `setup_started`/`setup_step` pair exists because the pre-node work "is otherwise
# silent between run_started and the first node" (setup_phase.py's own comment at the append site).
# Every other multi-minute stretch of a run had the same hole and no such pair, so an operator watching
# a live run saw a frozen panel for the whole of it. `phase_progress` is that same idea generalized
# ONCE, rather than a new event type per silent stretch: a beacon a long operation emits at each of its
# own step boundaries so the activity feed, the status strip and the in-flight node card can all say
# WHICH step is running and for how long.
#
# ONE type, not one per stage, because invariant #7 makes every new type a registry + narration +
# diagram change, and the thing that actually has to be typo-proof is the (stage, phase) PAIR — which
# `PROGRESS_PHASES` below closes and `assert_progress_phase` enforces at every append site. A bare
# string phase would render as an empty chip and no test would notice.
#
# DIAGNOSTIC on purpose. It must never fold: it is emitted at a rate the fold has no reason to carry,
# it says nothing about selection, and a resume must reconstruct the same RunState from a log that has
# these rows and from one that does not. It is safe to append from a concurrent producer for the
# reason invariant #1 states for diagnostics — `speculation.py::_proposal_authority_seq` excludes
# DIAGNOSTIC_EVENTS wholesale, so a beacon landing inside a reservation's CAS window cannot lose it.
# That exclusion is the load-bearing property, NOT "the fold ignores it". The beacon has a second
# obligation since 2026-08-20 and it is the opposite kind: a phase that SPENDS must ALSO open a span
# (`engine/shared.py::_paid_progress`), because a beacon alone leaves its money untraceable.
EV_PHASE_PROGRESS = "phase_progress"

# WHY THE RUN LOOP STOPPED. Diagnostic, appended exactly once as the loop unwinds, and it exists
# because the durable record could not answer that question at all.
#
# MEASURED over every run on this box on 2026-08-31: five carry a `pause` or a `run_finished` row
# and THREE (`rubertlite-dr-unified-v6`, `rubertlite-dr-unified-v9`, `e5small-dr-unified-v11`)
# carry neither. v11's last event is a `trust_scan`; anyone folding its log today sees a run that is
# still in flight, forever. Chasing it through the record ruled out a crash (`_run_engine_guarded`
# re-raises, and v11 PRINTED its summary), a budget stop (0 rows, no budget configured), max_nodes
# (12 of 24), an operator stop, a pause, and the approval exit (`require_approval=False`) — and then
# ran out of record. The loop has thirteen `break`/`return` statements and no invariant that any of
# them writes a reason.
#
# This is the same defect `card_build_done.skipped_reason` (8c7af6a7, "the nine bare `stale` exits
# are gone") and `node_repaired`'s bound (ffdb34e3) fixed one and two levels down: a bare exit reads
# as nothing happened. `unattributed` is deliberately a legal value — a row saying the engine could
# not name its own exit is still infinitely more than the silence it replaces.
EV_RUN_LOOP_EXITED = "run_loop_exited"

# The span exporter's own loss receipt is written BY the exporter (`AsyncJsonlSpanExporter`), so an
# exporter whose worker has stopped reports NOTHING: v12 lost 10.5 hours of spans in total silence
# while `events.jsonl` kept flowing normally, and `metrics()` — a "process-local, race-consistent
# exporter health snapshot" — was read by no surface in the product. The ENGINE is the one writer
# that survives a dead exporter, so it publishes that snapshot itself. Diagnostic, dedup'd, and
# emitted ONLY while the exporter is unhealthy: a run whose spans are fine appends no row at all.
EV_EVIDENCE_INVALIDATED = "evidence_invalidated"
EV_TRACE_EXPORT_HEALTH = "trace_export_health"

# THE BOARD'S OWN REFUSALS, written down. `classify_research_beliefs` answers, per memo, how many
# of its directions became open beliefs and why the rest did not — and until this row that answer
# reached a `_LOG.warning` and nothing else. Establishing that v12's cap refused 394 of 413
# proposals (including all 55 requests for the seed-replicate experiment) required reconstructing
# the board memo by memo and re-running the classifier, because the run records the memo BEFORE it
# classifies and never records the verdict.
#
# DIAGNOSTIC rather than BACKGROUND_APPENDABLE, and the two are not interchangeable here. Its
# siblings at the same append site (`hint`, `hypothesis_added`) are FOLDED events that the
# concurrent research task is licensed to write because they move no reader's position. This row
# is not folded at all — nothing needs it in RunState — and DIAGNOSTIC_EVENTS is excluded WHOLESALE
# from `speculation._proposal_authority_seq`, which is the stronger form of that same licence.
EV_BELIEF_ADMISSION = "belief_admission"

# A BUILT NODE THAT CHANGED NOTHING. Measured across the three e5small runs with workspaces: 2 of
# 47 parent edges are nodes whose SOURCE is byte-identical to the parent they claimed to modify —
# one on a false premise about that parent ("node 10's UNCLIPPED footprint" when node 10 was
# clipped), one a restatement of an experiment ten nodes earlier. Each paid a full train to
# re-measure its own parent. Nothing catches it: the novelty gate keys on operator+params and on a
# repo task the experiment is the code edit, `_intra_batch_dup` compares only siblings of one
# batch, and none of the thirteen `CARD_BUILD_SKIP_REASONS` is "identical to its parent".
#
# RECORDED, NOT REFUSED, on this rung: a refusal would have destroyed both of them, and they are
# the only replicates this box has produced (they answer the sigma question at |delta| 0.000573 and
# 0.002519). The operator gets the visibility and keeps the choice.
EV_NODE_BUILD_DELTA = "node_build_delta"

# The closed vocabulary of run-loop exits, in the registry shape this repo uses for every duck-typed
# word (`CARD_BUILD_SKIP_REASONS`, `CARD_STAGE_REFUSALS`, `REPAIR_VERDICTS`, `TRIAGE_ACTIONS`): a
# two-way AST guard keeps the loop's exits and this tuple in step, so a FOURTEENTH exit cannot be
# added without naming itself.
# EVERY MEMBER IS PRODUCIBLE, and the guard asserts it. A vocabulary carrying words the deriver
# cannot return is the "word no reader can branch on" defect in reverse: it reads as coverage that
# does not exist. The loop's finer exits — the leakage gate, the systemic gate, a forced-request
# drain, `_handle_create_actions` signalling break — all collapse into one of these five today,
# because the derivation reads the FOLD and the fold does not record which `break` was taken. Adding
# them is the second rung: name them at the exits, then extend this tuple in the SAME change.
RUN_EXIT_REASONS: tuple[str, ...] = (
    "finished",              # the report was written — `state.finished`
    "aborted",               # an operator abort/stop landed — `state.stop_requested`
    "paused",                # a pause latched: an operator stop or one of the three breakers
    "awaiting_approval",     # HITL: EV_APPROVAL_REQUESTED is on the log, the run is resumable
    "unattributed",          # the loop exited and the engine could not name why — see above
)


# The stop reasons that mean SPANS ARE BEING LOST, as opposed to a worker parking between submits.
# Deliberately a denylist of the harmful ones rather than an allowlist of the benign: a SIXTH reason
# added to `TRACE_WORKER_STOP_REASONS` without touching this set reads as routine, which is the safe
# direction for a diagnostic that must not cry wolf. `tests/test_trace_export_health_is_published.py`
# pins both halves.
_TRACE_WORKER_STOPS_THAT_LOSE_SPANS = frozenset({"crashed", "receipt_failed", "abandoned"})


def trace_export_unhealthy(snapshot) -> bool:
    """Is this exporter health snapshot worth a durable row?

    THREE INDEPENDENT SYMPTOMS, any one of which means spans are being lost right now:

      * `shutdown` — the exporter stopped accepting and never resumes (`_accepting` is set False
        in exactly two places, and `shutdown()` is the terminal one);
      * a dead worker with rows still QUEUED — an idle exporter with an empty queue legitimately
        has no thread, so the queue is what separates "resting" from "stranded";
      * any recorded loss — a drop, an export failure, or a loss receipt that itself failed to
        write, which is the exact circularity that made v12's outage silent.

    A healthy exporter matches none of them, which is what keeps this off a good run's log.
    """
    if not isinstance(snapshot, dict):
        return False

    def _count(key: str) -> int:
        value = snapshot.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    if bool(snapshot.get("shutdown")):
        return True
    # A WORKER THAT DIED FOR A BAD REASON, and this clause exists because the three tests below
    # showed the predicate silent on exactly the case the row was written for. `core/tracing.py::
    # TRACE_WORKER_STOP_REASONS` landed after this predicate did, and it splits the five terminal
    # paths that used to be byte-identical from the outside: `idle` and `retired` are ROUTINE — the
    # worker parks and the next submit restarts it — while `crashed` (an exception escaped the
    # loop), `receipt_failed` (the loss receipt itself could not be written) and `abandoned`
    # (terminal ownership released; this process may no longer write spans) each mean spans are
    # being lost NOW. Before this, a crashed worker with an empty queue and no drops published
    # nothing, which is precisely v12's shape: no receipts, no drops, no thread, no row.
    if str(snapshot.get("worker_stop_reason") or "") in _TRACE_WORKER_STOPS_THAT_LOSE_SPANS:
        return True
    if not bool(snapshot.get("worker_alive")) and _count("queued_spans") > 0:
        return True
    return any(_count(key) > 0 for key in
               ("dropped_spans", "export_failures", "loss_receipt_failures"))


def trace_export_health_signature(snapshot) -> tuple:
    """The part of an exporter snapshot that DECIDES health — the dedup key for the durable row.

    The engine writes one `trace_export_health` row per distinct unhealthy STATE. Fingerprinting the
    whole snapshot does not answer that question and quietly answers a different one: `metrics()`
    also carries `accepted_spans`, `exported_spans`, `queued_spans` and `buffered_bytes`, which move
    with essentially every span, while `trace_export_unhealthy` LATCHES — `_drop_counts` and
    `_export_failures` are cumulative and never reset. So after ONE transient drop the predicate is
    True forever, the fingerprint differs on every outer-loop turn, and a ~25-key row is appended
    and fsync'd each time: on the ~2.5 min/turn rate this repo measured, roughly 580 rows and 580
    fsyncs per 24 h run, on a FUSE run dir where this file's neighbour records ~200 ms per append —
    for a fact that never changed.

    So the key is exactly the facts the predicate reads, and nothing else. The three LOSS counters
    stay raw, because a loss that is still growing genuinely is news and the row records how much;
    `queued_spans` is reduced to the boolean the predicate asks it for, since on a live exporter it
    moves every turn while answering the same question. The throughput counters — `accepted_spans`,
    `exported_spans`, `buffered_bytes` — decide nothing here and are simply absent.

    It lives beside the predicate so a fourth symptom cannot be added to one and forgotten in the
    other. The row still carries the FULL snapshot: the throughput counts are what an operator
    wants to read; they are just not what makes a state new.
    """
    if not isinstance(snapshot, dict):
        return ()

    def _count(key: str) -> int:
        value = snapshot.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    return (
        bool(snapshot.get("shutdown")),
        bool(snapshot.get("worker_alive")),
        str(snapshot.get("worker_stop_reason") or ""),
        _count("queued_spans") > 0,
        _count("dropped_spans"),
        _count("export_failures"),
        _count("loss_receipt_failures"),
    )


def run_exit_reason(state) -> str:
    """Name the run loop's exit from the FINAL FOLD, in `RUN_EXIT_REASONS`.

    Derived, not passed. Thirteen hand-set locals would be thirteen chances to forget one and would
    add control flow to the hottest loop in the engine; a derivation is complete by construction and
    cannot disagree with the state a reader reconstructs from the same log.

    ORDER IS THE SEMANTICS. `finished` wins over everything: a run that wrote its report ended, and
    a pause latched on the way out does not un-end it. `aborted` precedes `paused` because
    `replay._on_pause` latches a pause for an abort too, and "the operator stopped it" is the more
    specific answer. `awaiting_approval` is last of the named ones because it is the only resumable
    state that is neither a pause nor a stop.
    """
    if getattr(state, "finished", False):
        return "finished"
    if getattr(state, "stop_requested", False):
        return "aborted"
    if getattr(state, "paused", False):
        return "paused"
    if getattr(state, "awaiting_approval", False):
        return "awaiting_approval"
    return "unattributed"
# WHICH long operation is reporting. Closed so that a stage name can be rendered as a label without
# every reader re-deriving the vocabulary.
PROGRESS_STAGE_BUILD = "build"      # idea -> code: one node's whole build, `_create_node_scoped`
# TWO stages, and the absence of a `resume` one is a MEASURED result rather than an omission. A resume
# is just as blank as a build — every line of `Engine._enter_run` runs before the loop's first turn,
# so no node, marker or pending count has moved and the run looks dead — and beacons were added there
# and REVERTED, because the event log is the wrong channel for that particular wait. Thirteen tests
# across four files broke, and each was a real property: `test_speculation_runtime_gate` pins the log
# BYTES as unchanged when the receipt gate rejects a run (an authorization property, and the gate sits
# below the read a beacon would have to bracket); `test_report`/`test_stop_finalize_resume` broke on
# finalize RECOVERY, where the appended rows changed which branch the wrap-up handshake took and
# minted a fresh PAID scope instead of resuming the existing one; `test_end_to_end` and
# `test_settled_width_pins` pin exact event counts across a resume. That is invariant #1's warning
# arriving in practice — the question is never "does the fold read it?" but "does any reader key on
# it?", and the prologue is precisely where the authorization fences, the finalize-scope
# reconciliation and the width pins all read the raw log. Making a resume visible needs a channel
# that is NOT events.jsonl (a run-dir progress sidecar the server tails is the obvious candidate);
# adding a RESUME stage here without that channel would reintroduce all thirteen.
#
# THE PARAGRAPH ABOVE IS ABOUT THE RESUME PROLOGUE SPECIFICALLY, not about the set's size, and the
# `eval` stage below is exempt for the reason it names: what broke was thirteen readers that key on
# the raw log AT THE PROLOGUE — the authorization fences, the finalize-scope reconciliation and the
# exact width/event-count pins across a resume. An eval beacon lands nowhere near any of them.
# `eval_stages._emit_progress` does append `phase_progress` on the single-command path too, so every
# run's log did grow; that is the class of change this warning gates, and it was weighed rather than
# skipped.

# idea -> metric: one node's EVALUATION, i.e. the pipeline `run_command_eval` actually executes.
# It is the second long silent stretch, and the larger one: a build is minutes, an evaluation is
# hours. `stage_finished` is FOLDED and lands at each stage's COMPLETION, so between two stage rows
# the durable record says only "this node is being evaluated" — which is why every status surface in
# the UI labelled the whole of it "Training / evaluating". On a real repo pipeline
# (`mine` -> `train` -> `score`) that sentence is FALSE for two of the three stages, and it is false
# in the direction that matters: an operator reading "training" while a miner runs cannot tell a
# stalled miner from a healthy trainer.
#
# The engine could not answer it either. `train_monitor.resolve_stage_log` picks the freshest-mtime
# log and its own docstring concedes "the sandbox's live stage cursor genuinely is unobservable from
# here" — so the watchdog that may KILL a stage was naming its subject by a filesystem guess. This
# beacon is that cursor, published once by the only code that knows it: the stage loop itself.
PROGRESS_STAGE_EVAL = "eval"
PROGRESS_STAGES: frozenset[str] = frozenset({PROGRESS_STAGE_BUILD, PROGRESS_STAGE_EVAL})
# The steps of each stage, in the order they actually happen. The ORDER is meaningful to a reader (a
# UI may render a stepper) but it is NOT a contract the engine has to satisfy, and a surface that
# assumes every phase appears will be wrong on most real runs. Which ones fire is CONFIGURATION-
# dependent: a mechanical merge/debug idea never crosses the novelty gate; `repair` replaces
# `implement` only on the `debug` operator's error-feedback branch; and `reserve` fires on the serial
# `_create_node_scoped` path but NOT on the batch/staged lane that the shipped default width takes,
# because that lane reserves elsewhere. Measured on the offline quadratic smoke run: 12 propose,
# 8 novelty, 16 implement, 0 reserve, 0 repair. What IS a contract is membership —
# `assert_progress_phase` refuses anything else, so a renamed step goes red at its append site rather
# than rendering as a blank chip.
PROGRESS_PHASES: dict[str, tuple[str, ...]] = {
    PROGRESS_STAGE_BUILD: (
        "propose",     # the Researcher's proposal call — the long, wholly invisible one: it runs
                       # BEFORE `node_building` is appended, so until it returns the UI has no node
                       # to draw at all and the strip falls through to "Planning next experiment…".
        "novelty",     # `_apply_novelty_gate`, which may pay for a whole second proposal — and that
                       # second proposal is NOT this phase's money. It gets its own nested
                       # `repropose` SPAN (`engine/novelty.py::_repropose_phase`), because on
                       # runs-B it was 87 % of everything stamped `novelty` and reading the label
                       # as the gate's price is how doc 53 §2 got opened. No beacon for it: the
                       # loop IS still inside the gate, and this table's exact rows are pinned by
                       # `test_end_to_end` / `test_settled_width_pins`.
        "reserve",     # `_reserve_node_build` — the Card plan + the `node_building` append
        "implement",   # the Developer's implement call
        # NO `repair` phase. One existed for exactly one day: it bracketed `developer.repair` inside
        # the `debug` operator's build branch, and F5 deleted that branch on 2026-08-13 — the whole
        # justification for building a FRESH node to repair in was that the in-node loop had a fixed
        # count and had to hand off when it ran out, and F8 removed the count. Repair now happens
        # only inside `_evaluate`'s own loop, which is a different stage and would need its own
        # append site. Removed rather than left dangling, per the rule stated below: an entry no run
        # can reach renders a step the operator watches and never sees complete.
        "discarded",   # the proposal was PAID FOR and no node came of it: `_reserve_node_build`
                       # returned None because a control/research/lifecycle row won its CAS, and
                       # returning to the selection boundary is correct there. Registered because
                       # the branch used to return in SILENCE — no node, no card, no row — so a
                       # loss that costs a whole proposal was invisible in the log and
                       # unmeasurable afterwards. This beacon does not fix the loss; it counts it.
                       # Its `reason` says which loss: `reservation_lost_the_cas`, or
                       # `run_is_stopping` — the run halted while the proposal was paid for, and
                       # every create lane refuses it
                       # (`engine/shared.py::_beacon_discarded_proposal`).
    ),
    # There is deliberately NO `commit` phase for the fold-verify-and-append tail after the Developer
    # returns. It is seconds, not minutes, and it already ENDS in `node_created` — a folded event the
    # feed, the strip and the DAG all react to today. A phase whose only signal duplicates an existing
    # one is noise, and a phase listed here that nothing emits would be worse: this table is what a
    # UI stepper would render, so an entry no run ever reaches shows the operator a step that never
    # completes. Add one here only together with its append site.
    PROGRESS_STAGE_EVAL: (
        # ONE phase, and the pipeline stage's own name rides in the beacon's `name` DETAIL rather
        # than becoming a phase of its own. That split is forced, not stylistic: a phase is a CLOSED
        # word `assert_progress_phase` can refuse at the append site, and eval stage names are
        # AGENT-AUTHORED — `mine`, `train`, `score`, `data_prep`, whatever the Developer wrote into
        # `looplab_stages.json`. Registering them is impossible (the set is not knowable here) and
        # leaving the phase open would forfeit exactly the typo-proofing this table exists for. The
        # varying part therefore rides as detail, exactly as `node_id`, `operator` and `count`
        # already do for the build phases above.
        #
        # WHAT A READER MAY CONCLUDE FROM THE NAME: nothing. `train` is a slug the agent chose, and
        # `eval_log_plan`'s own docstring spends a page on why a stage NAME proves nothing. The
        # beacon therefore carries the resolved `role` (a `LOG_ROLES` member) beside the name, which
        # IS authenticated — it comes from the manifest declaration the engine already trusts to say
        # what runs and in what order. A surface that wants to claim "training" reads the role; a
        # surface that wants to SHOW the operator which step is running reads the name, because the
        # name is what that operator sees in the stage strip, the logs tab and the trace bands.
        "stage",
        # NO `repair` phase, and its absence is a decision rather than an omission. An inline repair
        # is a Developer call inside `_evaluate`'s own attempt loop, so it is genuinely a build-shaped
        # step happening under an eval — but it has no append site here, and this table's own rule
        # (stated for `commit` above) is that a listed phase nothing emits shows the operator a step
        # that never completes. Add it here together with its append site, not before.
    ),
}
# The two statuses get NAMES for the same reason the event type does: a beacon has no reader that
# fails loudly, so a reader comparing against a bare `"started"` degrades to "nothing is open"
# rather than raising. `PROGRESS_STATUSES` is DERIVED from them so the validation set and the
# names cannot drift apart, and its value is unchanged.
PROGRESS_STARTED = "started"
PROGRESS_FINISHED = "finished"
PROGRESS_STATUSES: frozenset[str] = frozenset({PROGRESS_STARTED, PROGRESS_FINISHED})


def assert_progress_phase(stage: str, phase: str, status: str) -> None:
    """Refuse an unregistered `phase_progress` triple AT THE APPEND SITE.

    A progress beacon has no reader that fails loudly: the fold skips it, and a UI keyed on an
    unknown phase renders nothing. So a typo'd `"implememt"` would ship as a silently missing signal
    — the exact class of defect invariant #7 exists for, and the exact thing this whole change is
    trying to remove. Raising here makes it a red test in any run that reaches the site instead.
    """
    if stage not in PROGRESS_STAGES:
        raise ValueError(f"unknown progress stage: {stage!r}")
    if phase not in PROGRESS_PHASES[stage]:
        raise ValueError(f"unknown progress phase for stage {stage!r}: {phase!r}")
    if status not in PROGRESS_STATUSES:
        raise ValueError(f"unknown progress status: {status!r}")
# FOLDED, despite sitting in this diagnostic block: `replay.py::_on_setup_finished` is registered in
# `_HANDLERS`, and the constant is correctly absent from DIAGNOSTIC_EVENTS below (the partition test
# would fail otherwise). Called out here the same way EV_RUN_SETUP_STARTED/FINISHED are, so a reader
# scanning the section header does not conclude the fold ignores it.
EV_SETUP_FINISHED = "setup_finished"
EV_DRIFT_UNAVAILABLE = "drift_unavailable"
EV_INJECT_FAILED = "inject_failed"
EV_BUDGET = "budget"
EV_READMODEL_SKIPPED = "readmodel_skipped"
EV_DEPS_INSTALLED = "deps_installed"
# What the repo's own source tree DECLARES its dependencies to be, and what LoopLab did about it —
# appended once per run at run-setup, before any install. `deps_installed` records what pip was
# asked for; this records what the REPO asked for, which is the half no run has ever carried. An
# operator reading `runs/rubert-dr-0807` cannot today tell that its Lightning is 2.6.5 against a
# `pytorch_lightning==1.5.1` pin, and `run_started.env` cannot tell them either — its `libs` list is
# a FIXED 17 packages (`search/speculation_quality.py::speculation_environment_fingerprint`) chosen
# to pin a calibration identity, and pytorch-lightning/sentence-transformers/faiss/tensorboard are
# none of them. Carries the decision too (`action`), so a tier that may not install says so instead
# of being silently absent.
EV_DEPS_DECLARED = "deps_declared"
# One charge against `inline_repair_retrain_cap`, recorded WHERE IT HAPPENS. It cannot ride on
# `node_repaired` the way `changed`/`stages_passed` do: that event is appended BEFORE the loop asks
# `_repair_forces_full_retrain`, so the field would always carry the pre-charge count and a resume
# would refund the last re-train — which is the one thing this cap exists to prevent, since it guards
# GPU hours rather than attempts. Diagnostic, so the FOLD ignores it — which is NOT the same as "its
# splice position cannot matter", as this comment claimed when the event was added on 2026-08-06.
# Other readers key on position: `engine/speculation.py::_proposal_authority_seq` fenced a paid
# proposal by comparing a max-seq for equality and excluded only the LLM-accounting rows, so any
# diagnostic row appended during that window discarded a Developer call the run had paid for. That
# fence now excludes DIAGNOSTIC_EVENTS wholesale, which is what makes this event's position
# immaterial — a property of the READERS, not of the event.
# `engine/evaluate.py::_durable_full_retrains` reads it straight off the log.
EV_FULL_RETRAIN_CHARGED = "full_retrain_charged"
# WHAT THE TRAINING PROCESS SAYS IT ACTUALLY RAN AT — `trainer_state.json::train_batch_size`, read
# off the node's own workdir at the metric read (`runtime/effective_batch.py`). One row per evaluated
# node that HAS such an artifact; every task that is not a transformers training records none, and
# that silence is the point (see the module's ABSENCE IS SILENCE rule).
#
# WHY IT IS AN EVENT AND NOT A FIELD ON `metric_provenance`. The record it completes is
# `applied_params`, which states its own bound — a statement about a DOCUMENT, never about an
# execution — and the batch is the coordinate where that bound has a measured cost:
# `docs/45-claim-surfaces-2026-08-20.md` §3.2 REFUSED `auto_find_batch_size` as the memory answer
# because transformers 4.51.0 keeps the DECLARED `per_device_train_batch_size` on `args` while the
# reduced one survives only in `trainer_state.json` and a `logger.debug` line, so a run would report
# a batch it never trained at. That document named the condition that lifts the refusal — the
# effective batch lifted into a DURABLE LoopLab event — and a field merged onto another event's
# payload is not that: it would be readable only through the terminal that carries it, absent from
# every node whose terminal is a failure, and invisible to a reader asking "what did this box
# actually train at" without folding.
#
# NOT AN `extra_metrics` CHANNEL, deliberately. The number comes off an artifact the CANDIDATE wrote,
# and CLAUDE.md's rule is that nothing derivable from such an artifact can authenticate its author —
# so it may not be spliced as an `engine`-channel metric, and it is not a secondary METRIC at all: it
# is a coordinate the process recorded about itself. It ranks nothing, gates nothing and cannot cost
# a node its terminal.
#
# DIAGNOSTIC, on `full_retrain_charged`'s ground and with the same caveat: the fold ignores it, and
# what makes its POSITION immaterial is that `_proposal_receipt_fence` excludes DIAGNOSTIC_EVENTS
# wholesale — a property of the readers, not of the event. Diagnostic is also what lets the eval
# worker thread append it at all (invariant 1).
EV_EFFECTIVE_TRAIN_BATCH = "effective_train_batch"
# CODE IDENTITY of one materialized lifecycle (doc 79, `engine/code_identity.py`): the commit in the
# run's private code repository (`code/repo.git`) whose tree is exactly what the engine seeded plus
# the node's overlay, parented on the base commit of the archive it was seeded from; a second row for
# the same seed names the in-place repair commit made at the terminal. DIAGNOSTIC: a record, read by
# no fold and no fence, appended from the eval worker thread like `workspace_seeded`.
EV_CODE_SNAPSHOT = "code_snapshot"
# THE EFFECTIVE CONFIGURATION one evaluation actually ran with (doc 79, `core/effective_config.py`):
# hyperparameter-shaped values read off the launch environment, the overlay's env files and the stage
# logs' configuration dumps, reconciled against the node's declared `Idea.params`. DIAGNOSTIC, on
# `effective_train_batch`'s ground: it ranks nothing, gates nothing and cannot cost a terminal.
EV_EFFECTIVE_CONFIG = "effective_config"
# ONE stage ROLLBACK decision — the Developer asserting that a LATER stage's failure was caused by an
# EARLIER stage that had already been counted successful, and the engine's answer. Written on BOTH
# outcomes (`accepted` true/false, with `refusal` naming which rung of the ladder said no) because the
# refusals are the half that has to be auditable: a rollback that is refused every attempt is a
# Developer stuck on a wrong guess, and a run where none are ever accepted is a feature nobody can
# use. Diagnostic for the same reason `full_retrain_charged` is, and safe for the same reason: no
# reader keys on its position, since `_proposal_authority_seq` excludes DIAGNOSTIC_EVENTS wholesale.
# `engine/evaluate.py::_durable_rollbacks` reads the ACCEPTED rows straight off the log, which is what
# makes "at most one rollback per suspect stage per node" survive a resume — a bound a resume refunds
# is not a bound, and this one guards hours of GPU time.
EV_STAGE_ROLLBACK = "stage_rollback"
# WHAT F8's REPAIR CRITIC ANSWERED, and on what evidence. One row per consultation, written whatever
# the verdict is — including `continue`, which is the row that matters most and the one a
# stop-shaped record would never hold.
#
# WHY IT IS AN EVENT AND NOT JUST A SPAN. The critic already had a `repair_critic` span, and it
# carried `{attempt, node_id, generation}` — the fact of a consultation and nothing about its answer.
# Measured on `rubertlite-dr-unified-v8`: 3 spans, `events: []` on every one, zero occurrences of the
# word "critic" anywhere in `events.jsonl`. Three reasons the span cannot be the record:
#   * `spans.jsonl` is DESTROYABLE and OPTIONAL. `serve/trace_clear.py` is an operator-facing button
#     that rewrites it, `serve/reset_transaction.py` lists it among the files a reset removes, and
#     tracing can be off entirely (`looplab timings` prints "tracing off or pre-tracing run"). F8's
#     premise is that a JUDGEMENT replaces a counter as the stop rule; the record of a stop rule
#     cannot be the one file the product offers to delete.
#   * Three of the six `CRITIC_SOURCES` never open a span at all — `not_wired` and `no_trajectory`
#     return before the `with`, and `unreachable` closes it as an error carrying no verdict. Those
#     are exactly the cases where "6 consultations, 0 stops" is misleading.
#   * The verdict has to be joinable to the durable repair chain it judged (`node_repaired` rows in
#     the same log), and a cross-file join through a sidecar with its own health caveats is not a
#     join an operator will make.
# It is NOT FOLDED, and that is the same decision stated from the other side: a `continue` moves no
# metric, champion, selectability or violation (`engine/evaluate.py` says so at the call site, doc 36
# requires it), so folding it would create `RunState` derived from an LLM verdict — one refactor away
# from a selection reader, which is precisely doc 36's line. A STOP does change the run, but through
# the `abandon` triage outcome and the node terminal that already fold; this row is the REASON beside
# them, never a second authority for them.
# Appended from `_evaluate`'s attempt loop under `_write_lock` — a concurrent eval child, which is
# invariant #1's `DIAGNOSTIC_EVENTS` seam (`deps_installed`/`full_retrain_charged` are appended from
# the same loop). Position-immaterial for the same READER-side reason they are:
# `speculation.py::_proposal_authority_seq` excludes DIAGNOSTIC_EVENTS wholesale.
EV_REPAIR_CRITIC_VERDICT = "repair_critic_verdict"
# THE ATTEMPT-SCOPED RECEIPT for one paid evaluation — the claim before the evaluator is invoked and
# the settle after it returns (doc 27 `paid-eval-has-no-attempt-scoped-receipt`; the serve/governance
# half of that item shipped as `serve/paid_ledger.py`'s claim->terminal ledger, this is the ENGINE
# half). `node_eval_started` is the NODE-lifecycle boundary and answers "was this node ever
# dispatched"; it is written once per lifecycle and carries no attempt, so it cannot answer the
# question the evaluator boundary actually raises: an evaluation may finish paid/external side
# effects — a training run, a submission, a remote job — and its terminal event is appended much
# later, so a process death in that gap leaves a resume unable to tell "never ran" from "ran and the
# record was lost", and the retry is indistinguishable from a first attempt.
#
# THE PAIR IS THE RECEIPT: a claim with no settle is an invocation whose outcome is unknown, and the
# id is DETERMINISTIC over (run, node, generation, attempt) — `engine/evaluate.py::eval_invocation_id`
# — so the resumed process re-derives the same key for the attempt it is repeating and can say so
# rather than re-mint an unrelated one. That is the reconciliable idempotency key the boundary needs;
# it is deliberately NOT a promise that the external side effect was undone, which LoopLab cannot make
# for an arbitrary evaluator. The repeat is STAMPED instead (`after_interrupted_attempt` on the claim),
# exactly as `eval_dispatch.py::_ensure_run_setup` stamps its own at-least-once repeat.
#
# DIAGNOSTIC, and that is load-bearing rather than incidental. These rows are appended PER ATTEMPT
# from the eval child, so a FOLDED pair here would land inside the speculative election's
# compare-and-swap window — the measured cost `_record_eval_start_boundary` documents (a depth-1
# treatment run silently became serial: 17 builds / 5 discards became 12 / 0). `DIAGNOSTIC_EVENTS` is
# excluded WHOLESALE from every seq-equality fence, so nothing keys on these rows' position, and the
# fold ignores them: the receipt is evidence about a paid invocation, never a second authority for a
# node's outcome (invariant #2 — the terminal is still exactly one `node_evaluated`/`node_failed`).
EV_EVAL_INVOCATION_CLAIMED = "eval_invocation_claimed"
EV_EVAL_INVOCATION_SETTLED = "eval_invocation_settled"
# …and what a RESUMED process did with an invocation that settled `ok` but whose node never got its
# terminal (the process died in between): `finalized` — the terminal was written from the recorded
# evidence (the settle row's own `result`, or the workdir's captured output) without re-running the
# evaluator — or `rerun`, with the `reason` no evidence was usable, so a repeat is never silent
# (`engine/settled_recovery.py`). Diagnostic for the receipt pair's own reason.
EV_EVAL_INVOCATION_RECOVERED = "eval_invocation_recovered"
# THE EVAL CANARY'S RECEIPT (`engine/eval_canary.py`, `Settings.eval_canary`): the start and the result
# of one canary run — the node's own stage chain on the task's declared tiny slice, in a scratch
# directory — before that attempt's full evaluation. `code_digest` is the node's committed manifest
# digest (`evaluate.py::_workdir_manifest_digest`), and a `passed` row for the same (node, generation,
# code_digest) is what lets a resumed process skip a canary it already paid for: the side effect is
# gated on this row, read straight off the log like `full_retrain_charged` (invariant #3).
#
# DIAGNOSTIC, for `eval_invocation_claimed`'s reason: appended per ATTEMPT from the eval child, so a
# folded row would land inside the speculative election's compare-and-swap window. The fold never
# reads it — a canary moves no metric, champion or selectability; its failure reaches the run only
# through the attempt's ordinary repair rows and the node's one terminal.
EV_EVAL_CANARY_STARTED = "eval_canary_started"
EV_EVAL_CANARY_FINISHED = "eval_canary_finished"
# THE OPERATOR'S COPY-OUT RAN (`eval.artifact_sync`, `engine/artifact_sync.py`; incident 2026-10-06:
# a 10-hour training's checkpoint lived only on a mount that went away). After a node's terminal the
# engine runs the operator's own command (`mc cp`, `rsync`…) over the node's workdir in a background
# thread; this row is its receipt. DIAGNOSTIC: appended from that thread, after the terminal, and read
# by nothing that decides — a copy that failed is reported, never a reason to fail the node.
EV_ARTIFACT_SYNCED = "artifact_synced"
# …AND ITS START (round 3): written by the copy's worker BEFORE the operator's command runs, so an
# engine that dies mid-copy leaves `started, never finished` on the log rather than nothing. The pair
# is keyed by (node_id, generation, sync_id); nothing re-runs a copy off a started row (no automatic
# retry: the operator's command is not known to be idempotent). DIAGNOSTIC for the same reasons.
# A copy whose workdir was rebuilt while it waited in the queue is closed WITHOUT running, its
# `artifact_synced` saying `skipped: "workdir_changed"` and `exit_code: null` (critic c3 item 1); one
# whose workdir links outside itself is closed the same way with `skipped: "workdir_links_outside"`
# (review 2026-10-08, `engine/artifact_sync.py::links_outside`); one whose engine ended first is
# never started and its start row stays open.
EV_ARTIFACT_SYNC_STARTED = "artifact_sync_started"
# AN OPERATOR IMPORT OF METRICS MEASURED AFTER THE RUN (`maintenance/import_metrics.py`, `looplab
# import-metrics`; incident 2026-10-06: nodes scored at @20 were re-scored at @200 by a service, and
# `metric_retarget` to @200 would have unranked every one of them). FOLDED
# (`events/replay.py::_on_extra_metrics_imported`): each key the node does NOT already carry is added
# on the `declared` channel and named in the reconstruction marker's `keys`; a key the node already
# carries is a LIVE record and is never overwritten. Written by a CLI holding `engine.lock`, so never
# beside an engine (invariant #1).
EV_EXTRA_METRICS_IMPORTED = "extra_metrics_imported"
# …and the same row written by a LIVE engine: `track_requested` (a CONTROL intent — UI, API, the
# Assistant, `looplab evaluate-track --live`) queues one declared `eval.tracks.<name>` over named
# settled nodes; the engine runs it in a background worker on the run's own GPU pool
# (`engine/track_lane.py`) and its MAIN task appends one `extra_metrics_imported` per measured node,
# then `track_done {idx}` — the positional receipt (`_advance_request_cursor`) that serves the queue
# head exactly once. A request with no receipt is re-run on the next resume; the fold ignores a key a
# node already carries, so a re-run records nothing twice (invariant #3).
EV_TRACK_REQUESTED = "track_requested"
EV_TRACK_DONE = "track_done"
# A PAUSE (or a stop) WITHHELD THIS LIFECYCLE'S EVALUATION WORK, and what it had already spent
# (doc 69 69.12a). A withheld attempt returns with NO terminal — the node stays pending, and the
# re-dispatch after the pause lifts continues the chain — so the seconds it had consumed (a passed
# canary whose full eval a pause refused to start, or the failed attempt DECIDE_REPAIR stopped
# repairing) had no durable home: the next terminal charged nothing for them, and
# `events/eval_occupancy.py` counted the whole pause as a running evaluation. `eval_seconds` is what
# no other row carries; the next terminal of the same lifecycle sums it
# (`engine/evaluate.py::_durable_withheld_seconds`), and the occupancy closes the busy interval at
# it. `at` names the withhold point (`EVAL_WITHHELD_POINTS`), `reason` whether the run was paused or
# stopping — or `infra_unavailable`: the attempt failed and the engine's own probe of the declared
# paths found the BOX broken (`runtime/infra_probe.py`), so the engine paused the run itself and the
# failure was charged to nobody (`engine/evaluate.py::EvaluateMixin._eval_infra_pause`).
#
# DIAGNOSTIC for `eval_canary_*`'s reason: appended from the eval child, per attempt. The fold never
# reads it; the charge reaches the run through the lifecycle's one terminal.
EV_EVAL_ATTEMPT_WITHHELD = "eval_attempt_withheld"
EVAL_WITHHELD_POINTS = ("admit", "before_launch", "after_canary", "decide_repair", "executor_reconcile")
EVAL_WITHHELD_REASONS = ("paused", "stopping", "infra_unavailable", "executor_unknown")
EV_WORKSPACE_SEEDED = "workspace_seeded"
# FOLDED (moved out of DIAGNOSTIC_EVENTS): the start of an arbitrary operator `run_setup` command is
# the only evidence that its side effects may have been applied. Without folding it, a kill between
# start and finish was indistinguishable from "never ran" and resume re-executed the command while
# still calling itself exactly-once. `RunState.run_setup_open` now carries that ambiguity forward.
EV_RUN_SETUP_STARTED = "run_setup_started"
EV_RUN_SETUP_FINISHED = "run_setup_finished"
# ------------------------------------------------------------------ live-watchdog log roles
# WHICH eval phase a watchdog verdict is about. These live here, not in `engine/train_monitor.py`,
# because they are part of the DURABLE vocabulary of `EV_TRAIN_MONITOR_ALERT.log_role` (below) —
# `events/digest.py` and every other reader must be able to name them without importing the engine
# (layering: `events` imports only `core`). `engine/train_monitor.py` imports and re-exports them, so
# `train_monitor.LOG_ROLE_*` remains the spelling engine code and tests already use.
#
# The roles are assigned by `train_monitor.eval_log_plan` from the eval's OWN resolved pipeline, and
# only `LOG_ROLE_TRAINING` carries kill authority — see that function's docstring for why a pipeline
# work stage cannot be PROVEN to be the training step and is therefore advisory.
LOG_ROLE_TRAINING = "training"    # the log that is the WHOLE eval's own work — judged AND kill-eligible
LOG_ROLE_WORK = "work"            # a pipeline work stage: judged (advisory), never kill authority
LOG_ROLE_SETUP = "setup"          # pip/dep install: no loss trajectory exists yet, by construction
LOG_ROLE_SCORE = "score"          # the pipeline's final, metric-producing stage: training already FINISHED
LOG_ROLE_AMBIGUOUS = "ambiguous"  # one filename, more than one possible writer — unattributable
LOG_ROLE_UNKNOWN = "unknown"      # no plan available / a log the plan cannot name — advisory only
LOG_ROLES: frozenset[str] = frozenset({
    LOG_ROLE_TRAINING, LOG_ROLE_WORK, LOG_ROLE_SETUP, LOG_ROLE_SCORE,
    LOG_ROLE_AMBIGUOUS, LOG_ROLE_UNKNOWN,
})

# Training-log monitor (engine/train_monitor.py): a NON-healthy verdict (watch|broken) from the per-eval
# LLM log observer. DIAGNOSTIC — the fold never reads it (splice-neutral even though the concurrent
# monitor appends it), so it cannot directly change lifecycle, ranking, or replay. The raw
# event may still enter a later Researcher prompt through watchdog_reflection; it also feeds owner
# attention + audit. Healthy verdicts stay trace-only except for a recovery transition after an alert.
# Every row carries the STAGE ATTRIBUTION the verdict was formed about: `log_role` (one of LOG_ROLES
# above) and, when the plan could name it, `stage`. They are what makes "which phase of the eval was
# this said about?" answerable from the durable log rather than only from the high-volume trace
# sidecar — a `broken` verdict about a `data_prep` stage narrated to the next Researcher as "training
# flagged broken ... loss is stuck at its initialization value" is a false statement about a node whose
# training had not started. Both are ADDITIVE: rows written before 2026-08-05 carry neither, and
# readers must default (an absent `log_role` means the attribution is unknown, NOT that it was training).
# When the monitor DECIDES to stop the run it also stamps the kill-attribution pair described on
# EV_ASHA_VERDICT below (`stop_decided` + `kill`, plus `kill_superseded_by` when a sibling watchdog won
# the claim); those fields are absent on an ordinary advisory row.
# `trajectory` (2026-08-14, additive) is the ENGINE'S OWN deterministic measurement of this stage's
# loss over the whole eval so far — direction/first/last/minimum/noise/net/points, from
# `engine/train_monitor.py::trajectory_row` — recorded BESIDE the model's verdict because the verdict
# is formed from a tail worth ~30 seconds of a multi-hour run and the two can disagree. It states
# what the loss DID, never what anyone concluded; `trajectory_veto: true` marks a row where the
# measurement is what refused a kill the other four conjuncts would have granted. Readers must
# default an absent `trajectory` to "the engine measured nothing" (an old row, or a log printing no
# parseable loss — `runs/rubert-dr-0807` writes 45 MB containing the string "loss" zero times),
# NEVER to "the loss was flat".
EV_TRAIN_MONITOR_ALERT = "train_monitor_alert"
# INNER AGENT PHASES, event-sourced (doc 52 row 16; doc 27's `inner-agent-phases-not-event-sourced`).
# `drive_tool_loop` reports the three moments of a phase through `core/phase_events.py`, and the
# engine's installed sink appends them: `started` {label, emit, tools, max_turns, time_budget_s,
# node_id?}, `checkpointed` {label, plan, todos:[{item, status}], turn} on every `update_plan`, and
# `completed` {label, exit: emitted|salvaged|fallback, turns, seconds}. DIAGNOSTIC: fold-ignored,
# fence-excluded, appended from whichever task or thread the loop runs on (the sink asserts the
# membership); a run without the sink (the assistant, a script) writes nothing.
EV_AGENT_PHASE_STARTED = "agent_phase_started"
EV_AGENT_CHECKPOINTED = "agent_checkpointed"
EV_AGENT_PHASE_COMPLETED = "agent_phase_completed"
# THE MEMORY RECORDS (doc 52 row 17; doc 27's `cross-run-tool-results-leave-no-invocation-record`,
# doc 52's `injected-priors-leave-no-structured-record`). `prior_injected`: which lesson rows (by
# `lesson_hygiene.lesson_id`), notes and case a role's cross-run prior was built from, appended by
# the MAIN task at every prior load (run start, each refresh), one row per role. `memory_read`: one
# row per cross-run / memory / skill TOOL call — an invocation id, the tool, bounded args, the
# sha256 + length of the exact rendered result and the row ids it showed — reported through the
# `core/phase_events.py` sink from wherever the loop runs. Both are DIAGNOSTIC: fold-ignored,
# fence-excluded, and the ONLY instrument the prior citation-rate audit
# (`events/prior_citations.py`) has.
EV_PRIOR_INJECTED = "prior_injected"
EV_MEMORY_READ = "memory_read"
# ASHA live-curve watchdog (engine/asha_monitor.py): a node whose latest INTERMEDIATE metric ranks below
# completed endpoints and/or comparable same-resource observations. New rows distinguish those verdicts;
# only enough underperforming same-resource evidence may trigger the kill. DIAGNOSTIC / fold-
# ignored; intervention is recorded by the node's single `node_failed` terminal, so concurrent append
# remains splice-neutral and replay-safe. The raw advisory row can still feed a later proposal through
# watchdog_reflection; that prompt effect is separate from fold/champion semantics.
EV_ASHA_RANK = "asha_rank"
# The ASHA watchdog's LLM STOP DECISION (engine/asha_monitor.py). The deterministic rank test above is
# only the EVIDENCE; when it fires past the grace window a judge sees the live curve, the same-resource
# sibling distribution + bar, the other metrics the run prints, and the training monitor's latest health
# verdict, and answers continue|watch|stop (`status`; "unavailable" when no client answered).
# Kill attribution is TWO bits, neither of which is "the node stopped" — that is knowable only from the
# node's own terminal, and this row is written before it exists: `stop_decided` is what this watchdog
# decided, and `kill` whether it then WON the shared per-eval claim (`train_monitor.claim_watchdog_kill`)
# and therefore owns the terminal's reason; `kill_superseded_by` names the sibling that won instead.
# `kill: true` still does not prove a stop, because `engine/evaluate.py` reaches its kill branch only
# after THREE pre-emptions, any of which returns first with a DIFFERENT terminal: a `reset` that
# SUPERSEDED this lifecycle (`_record_superseded`), an operator `abort`/Card drop (`aborted and not ok`),
# and a usable result (`if kill_signal.get("kill") and not ok` — a kill claimed against an eval that
# had already produced a metric ends in `node_evaluated`). So a `kill: true` row can sit beside a
# superseded, aborted OR evaluated terminal, not only beside `node_failed`.
# Join to the node's single terminal for the outcome; these fields answer "which watchdog
# decided/claimed what" — a renderer that branches on `kill` alone (as `ui/src/Dock.jsx` once did)
# reports a superseded claim as an early kill. DIAGNOSTIC / fold-ignored as
# EV_ASHA_RANK: the judge runs in a concurrent per-eval task, so its splice position is thread-dependent
# and must not reach folded state — the stop itself is recorded by the node's single `node_failed`
# terminal (reason=asha_underperforming), which is what replay reads instead of re-invoking the LLM.
EV_ASHA_VERDICT = "asha_verdict"
# A served `fork` request whose `fork_done` receipt was spent but which produced NO node. The receipt
# is appended BEFORE `_create_node` on purpose (at-most-once beats duplicating a paid experiment), and
# `_create_node` can then decline silently in a live process: a lost proposal-authority CAS, a slot
# race, `paused`, or the novelty/card-contract gate dropping the proposal. The operator's request then
# vanished with the Researcher call already paid and nothing in the log saying so. DIAGNOSTIC /
# fold-ignored — the fork cursor already advanced, so this only makes the drop legible in the event
# log, `looplab replay` and the trace; it never re-serves the request or changes selection.
EV_FORK_UNFULFILLED = "fork_unfulfilled"
# A queued node-creating operator request (a `fork`, an `inject_node`, a forced ablation) that is
# WAITING FOR A NODE SLOT: the node budget (`max_nodes` + `add_nodes` + refunds) is spent, counting the
# slots open Card build requests already own, and `budget_extend {add_nodes}` is what admits it (doc
# 68 68.8). Measured on `minionerec-backbones-v10` (2026-09-27): inject idx 13 waited 20 minutes for a
# slot while every `inject_node` command read `succeeded` (its postcondition is the engine's ack) —
# nothing anywhere said it was parked, and the operator found out by reading the engine's code.
# Appended by the MAIN task once per parking episode (a new row only when the request or its numbers
# change), from the outer loop's forced-request serve and from the Card session, which can hold the
# loop head for a whole build. DIAGNOSTIC / fold-ignored: the queue cursor and the budget are already
# folded state, this only SAYS what they mean; `events/parked_requests.py` pairs each row with its
# request's receipt, so a served request stops being reported (the attention feed, `looplab inspect`).
EV_OPERATOR_REQUEST_PARKED = "operator_request_parked"
# The SHARED cross-run lessons store (`memory_dir/lessons.jsonl`, `meta_notes.jsonl`) could not be
# read or written — permissions, a full/quota'd/read-only network mount, a transient FS fault. That
# store is a DIFFERENT filesystem from the run dir, so a run whose own events.jsonl appends succeed
# can still lose every cross-run prior. Cross-run memory is advisory ("the store misses one batch"),
# so both sides degrade instead of failing the run; this row is how the degrade stays legible in the
# event log, `looplab replay` and the trace. `mode` is "read" or "write". DIAGNOSTIC / fold-ignored:
# it changes no state, and the read side deliberately does NOT advance `lessons_refreshed`, so the
# next cadence retries the same still-unread store rather than treating it as read.
EV_LESSONS_STORE_UNAVAILABLE = "lessons_store_unavailable"
# THE RANKINGS A STAGED CARD'S PROPOSAL MADE, held for the node the Card is built into (2026-09-29).
# The card-staging lane (`engine/card_reservation.py::_stage_card_creates`) proposes through the
# primary Researcher — the foresight panel — and no node exists yet, so its `finally` discarded the
# panel's telemetry and the node built later had nothing to publish. Measured on MiniOneRec inf13: 20
# `foresight_rank` spans, 17 of them in that lane, 2 `foresight_selected` rows and 0
# `hypothesis_ranked` / `card_ranked` rows. The staging loop now appends the snapshot (`foresight` =
# the panel's idea pick, `hyp_priority` = its board order, each with its ranking's trace ids) keyed by
# `card_id` on the MAIN task, and the node's creation publishes it as `foresight_selected` (and as
# `hypothesis_ranked` / `card_ranked`, but only while no NEWER board decision follows the row) with
# that node's id — the precoded commit and the serial Card claim alike
# (`engine/audit.py::AuditMixin._emit_staged_card_ranking`), once, for the Card's first node after
# the row. DIAGNOSTIC / fold-ignored: nothing the fold decides reads it, and it moves no fence. The
# engine reads it back by `card_id`, the way `skills_promoted` is read as a gate, and reads its ORDER
# against the other board decisions (a later staged board order or `hypothesis_ranked` supersedes
# it) — an order the main task alone writes, in staging order.
EV_CARD_RANKING_STAGED = "card_ranking_staged"

EV_UPSTREAM_PROPOSAL_STARTED = "upstream_proposal_started"
EV_UPSTREAM_PROPOSED = "upstream_proposed"
EV_UPSTREAM_PROPOSAL_FAILED = "upstream_proposal_failed"
EV_UPSTREAM_GATE_STARTED = "upstream_gate_started"
EV_UPSTREAM_EXECUTION = "upstream_execution"
EV_UPSTREAM_GATE_FINISHED = "upstream_gate_finished"
EV_UPSTREAM_GATE_ABANDONED = "upstream_gate_abandoned"
EV_BASE_ADVANCED = "base_advanced"
EV_NODE_OVERLAY_REBASED = "node_overlay_rebased"
# THE LIVE LANE'S QUEUE (doc 73 §2.5, `engine/upstream_serve.py`): an upstream propose/check/advance
# asked of a run whose engine is ALIVE and whose `upstream_mode` serves it is queued by the lane
# (`engine/upstream.py::UpstreamLane._queue_if_live`, the same writer and lock as every upstream row)
# and served by that engine between turns; `lane_op_done {idx}` is the positional receipt
# (`_advance_request_cursor`). Deliberately NOT `upstream_`-prefixed: the lane's ACK and history
# readers key on that prefix and an action id, and a queue entry is neither a claim nor a verdict.
EV_LANE_OP_REQUESTED = "lane_op_requested"
EV_LANE_OP_DONE = "lane_op_done"
# WHAT THE DEVELOPERS AT WORK WERE TOLD (doc 73 §4.2 G1, `engine/upstream_hints.py`): one row per live
# `base_advanced`, by the MAIN task — the exact bounded notice and the Developer sessions open to hear
# it. FOLDED into the upstream history. `upstream_hint_delivered` is the DIAGNOSTIC receipt the
# Developer's own worker thread appends when a session actually heard it at a tool-loop turn boundary.
# No `action_id` on either: the lane's ACK readers key on that.
EV_UPSTREAM_HINT_ISSUED = "upstream_hint_issued"
EV_UPSTREAM_HINT_DELIVERED = "upstream_hint_delivered"
# THE KILL SWITCH (doc 73 §4.2 G2): a CONTROL intent (UI / API / MCP through `/commands`) —
# `enabled: false` stops every AUTOMATIC upstream step of a live run (the author, the automatic check
# and advance), `true` lets them resume; operator-queued operations are still served. Folded into
# `RunState.upstream_auto_paused` and into the upstream history (who stopped it, why).
EV_UPSTREAM_AUTO_SET = "upstream_auto_set"
# AN AUTOMATIC STEP THE LIVE ENGINE HELD BACK (doc 73 §4.2 G3/G4): a passed gate past
# `Settings.upstream_advances_per_hour` (`op: advance`, once per proposal), or the author past
# `Settings.upstream_author_usd` (`op: author`, once). DIAGNOSTIC — the audit of a cap, like
# `lane_authored`; the cap itself is re-read from the log and the settings every turn. Also an
# automatic check or advance the lane REFUSED for a reason about the proposal itself
# (`reason: "refused:<code>"`, once per proposal and op): `upstream_serve.py::auto_next_op` reads it
# back off the raw log and never asks that step again, in this process or the next.
EV_LANE_HELD = "lane_held"
# THE AUTOMATED AUTHOR's record (doc 73 §2.5, `engine/upstream_author.py`): one row per source
# lifecycle it paid to draft for — drafted (the lane's own propose rows follow under the same action
# id), declined by its critic, skipped, or failed. DIAGNOSTIC: the fold reads nothing of it; the
# author reads it back off the raw log so a re-entry never pays twice. Not `upstream_`-prefixed for
# the reason above: it shares its action id with the proposal it may become.
EV_LANE_AUTHORED = "lane_authored"
# The mode a live engine ARMED the upstream lane with, once per engine process
# (`engine/upstream_serve.py::serve_upstream_requests`): what the UI reports, because an engine keeps
# serving that mode until it restarts whatever the snapshot says since. It carries the caps that
# engine enforces (`author_usd_cap`, `advances_per_hour`) for the same reason. DIAGNOSTIC.
EV_LANE_ARMED = "lane_armed"

ALL_EVENT_TYPES: frozenset[str] = frozenset(
    v for k, v in globals().items() if k.startswith("EV_") and isinstance(v, str)
)


def standing_hint_dedup_key(data) -> tuple:
    """Semantic identity for one standing hint without collapsing authority classes.

    Deep Research still writes the legacy ``hint`` event for replay compatibility, but its model
    output is advisory rather than operator-authored. Equal text across those two classes is not a
    duplicate: a later human instruction must remain durable and reach the operator-authority prompt
    block. All historical/non-deep sources retain the operator class for backward compatibility.
    """
    row = data if isinstance(data, dict) else {}
    authority = "deep_research_advisory" if row.get("source") == "deep_research" else "operator"
    if "directive_id" in row:
        return (row.get("directive_id"), row.get("topic"), row.get("status", "active"),
                tuple(row.get("supersedes") or []), row.get("text"), authority)
    return row.get("text"), authority

# Engine invariant #1 states "only the main task appends" — this set is the ONE enforced
# exception (previously a prose comment in `_spawn_research`): event types a BACKGROUND task may
# append. Membership requires BOTH properties, and `tests/test_background_appendable.py` proves
# them: (a) SELECTION-NEUTRAL — the fold never reads the event for node selection, so a
# thread-schedule-dependent position in events.jsonl cannot change which node wins; (b) the fold
# handles it ORDER-TOLERANTLY. (EV_HINT does mutate `pending_hints`, so a background hint racing
# an operator `replace` hint can change which STEERING text survives a resume — accepted:
# steering is transient advice; selection is what replay must pin. EV_HYPOTHESIS_ADDED only
# appends to the `hypotheses_added` board list — same class: board order is transient advice,
# selection is untouched.) `research_cadence._record_deep_research` gates its three domain records;
# EV_LLM_USAGE can additionally arrive through the durable accountant sink while that background
# role is calling its client. The splice test proves every member remains selection-neutral regardless
# of thread-dependent position.
BACKGROUND_APPENDABLE: frozenset[str] = frozenset({
    EV_RESEARCH_COMPLETED, EV_RESEARCH_ATTEMPTED, EV_HINT, EV_HYPOTHESIS_ADDED, EV_LLM_USAGE,
    EV_LITERATURE_RETRIEVED,
})

# Invariant #1's OTHER thread-side seam, registried for the same reason. `_ensure_run_setup`
# (engine/eval_dispatch.py) appends these FOLDED events from an eval WORKER THREAD — `_run_eval`
# runs under `anyio.to_thread` from `_evaluate` — so they are outside `_write_lock` and outside
# BACKGROUND_APPENDABLE/DIAGNOSTIC_EVENTS/the per-node parallel-build seam. It is safe because
# `EventStore.append` serializes bytes, `_run_setup_lock` makes the section once-per-run, and the
# fold keys `run_setup_open`/`run_setup_done` purely BY COMMAND — never by position, node or
# ordering against any other event. That argument was prose at the append site and nothing checked
# it; membership here is asserted at the append site and guarded by
# `tests/test_setup_thread_appendable.py`, so widening thread-side folded appends can no longer
# happen silently.
SETUP_THREAD_APPENDABLE: frozenset[str] = frozenset({
    EV_RUN_SETUP_STARTED, EV_RUN_SETUP_FINISHED,
})

# Invariant #1's FOURTH writer, and the one it did not name. The invariant says "UI/CLI append only
# control intents (allow-listed in `serve/protocol.py::CONTROL_EVENTS`)" — the ASSISTANT'S TOOL
# LAYER is neither, and `tools/run_control_tools.py::RunControlTools` appends these two FOLDED
# types directly. Neither is in `CONTROL_EVENTS`; `node_tombstoned` has no other writer in the tree
# at all. So the seam existed, was reachable by an LLM, and was declared nowhere.
#
# Registering it is NOT a promotion to a control intent. It is the same move `BACKGROUND_APPENDABLE`
# and `SETUP_THREAD_APPENDABLE` make for the engine's own thread-side seams: state the exception, at
# the site, with a guard, so a FIFTH folded type cannot join it silently. Making these two tools
# command-backed (the `submit` path their eight siblings already take, with an idempotency key and
# an observed generation) is the larger correct end state and is a separate change: it needs a
# `ControlSpec` row in each of `control_validation.py`'s five tables, a worker phase for the
# `config.snapshot.json` mirror the gate write also owes, and a purge path for the tombstone's
# irreversible sibling.
#
# What membership REQUIRES, and both members satisfy: the write goes through the tool layer's
# `_mutation_intent` + `commands.mutation_guard` generation fence (so it cannot land on a
# post-reset replacement run), and it appends under the tail CAS its own read formed against —
# `node_tombstoned` with `expected_last_seq=expected_tail`, `trust_gate_changed` through
# `events/trust_gate.py::apply_trust_gate`, which is also the config PUT's writer. That second one
# is the reason this registry is worth having: until it landed, the tool appended BARE while its
# router twin CASed, retried and refolded for idempotence — one rule, two implementations, and the
# weaker one was the LLM-driven one.
#
# Guarded in both directions by `tests/test_assistant_appendable.py`, which re-derives the appended
# types from the provider's own `ast.Call` nodes.
ASSISTANT_APPENDABLE: frozenset[str] = frozenset({
    EV_TRUST_GATE_CHANGED, EV_NODE_TOMBSTONED,
})

# Invariant #1's FIFTH writer: the live upstream lane's QUEUE (doc 73 §2.5). `UpstreamLane.
# _queue_if_live` (engine/upstream.py) appends this FOLDED type from whatever process asked — the
# API's upstream routes, the Assistant's upstream tools, MCP — while an engine is ALIVE. It is not a
# control intent: the lane validates the body itself (the Maintainer contract, the retained request
# and its hash) under its own `.upstream.lock` with a durable append, so routing it through
# `serve/protocol.py::CONTROL_EVENTS` would open a second, weaker intake for the same row. Declared
# here instead, for the reason the other registries exist: the seam was reachable while the engine
# ran and named nowhere (critic 2026-10-08).
#
# What membership REQUIRES: its position keys nothing but its own queue. The fold appends one
# `lane_op_requests` entry per row and `lane_op_done {idx}` advances the cursor through a POSITION
# among those rows only (`_advance_request_cursor`), so a request landing anywhere after the receipts
# of the requests before it folds to the same state; it is never inside a paid proposal's receipt
# window (`_proposal_receipt_fence` asserts nothing it moves). Asserted at the append site and
# guarded in both directions by `tests/test_lane_queue_appendable.py`, which re-derives the writers
# by AST and proves the splice neutrality on a fold.
LANE_QUEUE_APPENDABLE: frozenset[str] = frozenset({
    EV_LANE_OP_REQUESTED,
})

# Conditional extension for legacy Hypothesis/Policy selection only. ``hypothesis_merged`` became a
# Card ownership/lifecycle input when native Card selection landed, so it is not universally neutral.
# The overlap call site must prove Card-driven selection is off; Card mode performs consolidation only
# on the joined main-task decision boundary.
#
# ITS BYTE POSITION IS NOW LOAD-BEARING, which is invariant #1's real question ("does any reader key
# on its position?") answered YES since `card_ledger`'s `aliases.canon_at`: a `card_dropped` resolves
# its target through the merge edges durable AT THAT POINT, so a drop landing before vs after a
# merge receipt folds to a different card. In LEGACY mode this event may be appended from the
# concurrent research task while an operator `card_dropped` control append races it, and neither
# writer orders against the other. The Card-mode gate is what keeps that unreachable where it would
# matter — consolidation happens on the joined main-task boundary — and it is the reason this
# registry is conditional rather than a plain extension of BACKGROUND_APPENDABLE. Any further use of
# `canon_at` has to re-ask this question, and `tests/test_background_appendable.py`'s
# splice-neutrality proof does not model a racing drop.
NON_CARD_SELECTION_BACKGROUND_APPENDABLE: frozenset[str] = frozenset({
    EV_HYPOTHESIS_MERGED,
})

# Event types the fold DELIBERATELY does not handle — diagnostic / sidecar records that exist for the
# live activity feed, the audit trail, and observability, but never mutate the RunState projection
# (`replay.fold` skips them for forward-compat). This is the explicit half of the folded/diagnostic
# PARTITION that `tests/test_event_types.py` enforces: every registered type must be EITHER in
# `replay._HANDLERS` (folded) OR in this set (diagnostic), never both and never neither — so adding a
# new event type FORCES a conscious "does the fold read this?" decision (arch-review §5 P2: the old
# source-scan test went dead after the fold became a dispatch table, leaving coverage unprotected).
# The payload contract each type carries is at the END of this module
# (`EVENT_PAYLOAD_KEYS`, doc 52 row 30) — including this partition, which the generated
# reference prints beside every row.
DIAGNOSTIC_EVENTS: frozenset[str] = frozenset({
    EV_SETUP_STARTED, EV_SETUP_STEP, EV_PHASE_PROGRESS, EV_RUN_LOOP_EXITED,
    EV_TRACE_EXPORT_HEALTH, EV_BELIEF_ADMISSION, EV_NODE_BUILD_DELTA,
    EV_DRIFT_UNAVAILABLE, EV_INJECT_FAILED, EV_BUDGET, EV_DATA_SHIFT,
    EV_READMODEL_SKIPPED, EV_DEPS_INSTALLED, EV_DEPS_DECLARED, EV_FULL_RETRAIN_CHARGED,
    EV_STAGE_ROLLBACK, EV_REPAIR_CRITIC_VERDICT, EV_TRUST_SCAN, EV_EFFECTIVE_TRAIN_BATCH,
    EV_CODE_SNAPSHOT, EV_EFFECTIVE_CONFIG,
    EV_WORKSPACE_SEEDED,
    EV_LOG_REPAIRED, EV_REFLECTION_NOTE, EV_SKILLS_PROMOTED, EV_LESSONS_RECONCILED,
    EV_COMMAND_ACK, EV_FINALIZE_STEP, EV_REPORT_REFRESH_STARTED, EV_REPORT_REFRESH_FAILED,
    EV_REPORT_REVIEW_STARTED, EV_REPORT_REVIEW_COMPLETED, EV_REPORT_REVIEW_FAILED,
    EV_CONCEPT_LENS_STARTED, EV_CONCEPT_LENS_COMPLETED, EV_CONCEPT_LENS_FAILED,
    EV_TRAIN_MONITOR_ALERT,
    EV_HYPOTHESIS_MERGE_REVIEWED,
    EV_ASHA_RANK,
    EV_ASHA_VERDICT,
    EV_FORK_UNFULFILLED,
    EV_OPERATOR_REQUEST_PARKED,
    EV_LESSONS_STORE_UNAVAILABLE,
    EV_CARD_RANKING_STAGED,
    # EV_ENV_CHANGED moved to the FOLDED set (F18): it now sets a dedup flag (RunState.env_changed) so
    # the drift note is emitted once, not re-appended on every resume of an upgraded run.
    EV_AGENT_PHASE_STARTED, EV_AGENT_CHECKPOINTED, EV_AGENT_PHASE_COMPLETED,
    EV_PRIOR_INJECTED, EV_MEMORY_READ,
    EV_EVAL_INVOCATION_CLAIMED, EV_EVAL_INVOCATION_SETTLED, EV_EVAL_INVOCATION_RECOVERED,
    EV_EVAL_CANARY_STARTED, EV_EVAL_CANARY_FINISHED, EV_EVAL_ATTEMPT_WITHHELD,
    EV_TASK_CHANGED, EV_ARTIFACT_SYNCED, EV_ARTIFACT_SYNC_STARTED,
    EV_UPSTREAM_HINT_DELIVERED, EV_LANE_HELD,
    EV_LANE_AUTHORED, EV_LANE_ARMED,
})

# ROWS THAT CANNOT MOVE A DECISION FENCE — one named predicate, because each fence spelling its own
# set is how the finalize fence went wrong (review 2026-09-22, EVT-01). A fence compares "the log
# since my claim" against "nothing that changes my decision", and three kinds of row qualify:
#   * every DIAGNOSTIC type: fold-ignored, so its splice position has no folded meaning by
#     construction (invariant #1 already says these are "excluded wholesale from every seq-equality
#     fence" — `finalize_scope_quiescent` did not do it, and the phase sink added 2026-09-09 put
#     `agent_phase_*` rows INSIDE the finalize window: a finish report driven by a tool loop then
#     abandoned its own scope, bought another report on the next turn, and never finished);
#   * `llm_usage`: the cost delta of the paid call made INSIDE the window;
#   * EXCEPT `finalize_step`: diagnostic, but it names a SCOPE, and another finalization's step is a
#     competing decision the fence must still see (the own-scope row is filtered by scope first).
FENCE_NEUTRAL_EVENTS: frozenset[str] = frozenset(
    (DIAGNOSTIC_EVENTS - {EV_FINALIZE_STEP}) | {EV_LLM_USAGE})

# --------------------------------------------------------------- THE PAYLOAD CONTRACT (doc 52 row 30)
#
# Everything above states the ENVELOPE and the evolution rules and nothing about what any type
# CARRIES: 65 of the constants had no describing comment, the fold reads 364 distinct (handler, key)
# pairs, and ten types were named in no document. Invariant #5's additive-only rule cannot be checked
# against a contract that exists only as handler code, so here is the contract, one row per
# registered type. It is what `docs/guide/event-reference.md` is generated from
# (`python -m looplab.events.event_reference`) and what `tests/test_event_payload_contract.py`
# re-derives from source — both sides — on every run:
#
#   * every key `replay.fold` reads off a payload, FOLLOWING the helpers a handler hands it to, is
#     declared here or the guard is red. A handler that starts reading `d["new_key"]` with no row is
#     the DEAD-READER defect (`RunTools._research_memo` keyed for six weeks on a `summary` no writer
#     produced) turned into a test failure;
#   * every key a writer PUTS in a payload is declared here too — `store.append(EV_X, {…})`,
#     `append_many`, and the wrappers (`_append_proposal_event`, `emit_phase_event`) alike;
#   * `required` is what a writer must write TODAY, and that is CHECKED: every literal writer of the
#     type must write every required key unconditionally. It is deliberately NOT a claim about old
#     rows — a log written before a key existed does not carry it, which is the whole point of
#     invariant #5 — so the fold defaults BOTH halves, and the guard proves it by folding every
#     registered type with an EMPTY payload;
#   * `stored_whole` marks the types whose handler keeps the payload OBJECT (`st.archive = d`,
#     `st.novelty_events.append(d)`). For those the fold has no key contract at all: whatever a
#     writer puts in the dict reaches `RunState` and every projection over it, so a key added there
#     is a new field of the UI's data model, not a private note. It is re-derived by the guard —
#     by FOLDING each type with a marker key and looking for the marker in the raw accumulated
#     state, since the AST scan it used to trust over-approximated (review 2026-09-22, EVT-05).
#
# THE CHEAP MECHANICAL VERSION — join "keys the fold reads" against "keys a writer writes", convict
# the difference — was tried 2026-09-02 and does not answer this, which is why this table is
# authored rather than generated. Run over the tree it reports four types whose handler reads a key
# no writer writes, and all four are artifacts of the scan: `hint`/`replace` and `pause`/`node_id`
# are CONTROL INTENTS whose payload `serve/control_validation.py` normalizes rather than spelling as
# a literal, and `node_failed`/`node_repaired` build their payload in a variable. The write side is
# enumerable only for literal payloads, so a join over it is too weak to convict — hence a DECLARED
# vocabulary that both sides are checked against, rather than an inferred one.
#
# Adding a key: put it in `optional` — never in `required`, because no existing log carries it —
# give the reader a default, and regenerate the page. Adding a TYPE: the four steps at the top of
# this module plus a row here; the guard refuses a registered type with no contract, and a contract
# row for a type that is not registered.
@dataclass(frozen=True)
class PayloadContract:
    """What one event type's ``data`` dict carries.

    ``summary`` is the one-line description the generated reference prints; ``required`` and
    ``optional`` partition the declared vocabulary (a key may never be in both). ``stored_whole`` is
    re-derived by the guard — a marker key folded through ``replay.py`` — rather than trusted from
    here.
    """

    summary: str
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    stored_whole: bool = False

    @property
    def keys(self) -> frozenset[str]:
        """Every key this type is declared to carry."""
        return frozenset(self.required) | frozenset(self.optional)


EVENT_PAYLOAD_KEYS: dict[str, PayloadContract] = {
    "node_overlay_rebased": PayloadContract("A future lifecycle's effective overlay, after verified base migration or exact capability absorption.", required=("deleted", "files", "generation", "node_id", "selector"), optional=("attempt",)),
    "upstream_proposal_started": PayloadContract("Durable claim before run-owned Maintainer work; optional pointer to the retained original request.", required=('action_id', 'proposal_id', 'request_hash'), optional=('request_path',), stored_whole=True),
    "upstream_proposal_failed": PayloadContract("A proposal failed; no gate permission.", required=('action_id', 'code', 'proposal_id', 'request_hash'), stored_whole=True),
    "upstream_proposed": PayloadContract("Generalized capability with immutable candidate archive and separate source recipe.", required=('action_id', 'base_revision', 'capability_paths', 'commit', 'critic', 'expected_base_revision', 'flag', 'hunk_hashes', 'manifest_hash', 'old_selector', 'proposal_id', 'repair_trigger_nodes', 'request_hash', 'selector', 'source_node_id', 'source_recipe', 'source_signature', 'summary'), optional=('rebased_from', 'repair_only', 'source_overlay_hash'), stored_whole=True),
    "upstream_gate_started": PayloadContract("Claim before real equivalence/regression work; no implicit retry.", required=('action_id', 'input_identity', 'proposal_id', 'request_hash'), stored_whole=True),
    "upstream_execution": PayloadContract("Separate charged gate execution, never a node score.", required=('action_id', 'execution', 'proposal_id', 'request_hash'), stored_whole=True),
    "upstream_gate_finished": PayloadContract("Measured gate verdict bound to actual source and inputs.", required=('action_id', 'evidence_token', 'proposal_id', 'request_hash', 'result'), stored_whole=True),
    "upstream_gate_abandoned": PayloadContract("Operator recovery of an interrupted claim; grants no pass.", required=('action_id', 'claim_action_id', 'proposal_id', 'reason', 'request_hash'), stored_whole=True),
    "base_advanced": PayloadContract("Explicit CAS — the stopped lane's, or the live engine's (`in_engine`): only future lifecycles adopt the verified base.", required=('action_id', 'evidence_token', 'flag', 'from_revision', 'gate_seq', 'hunk_hashes', 'proposal_id', 'request_hash', 'selector', 'source_node_id', 'summary'), optional=('in_engine',), stored_whole=True),
    "lane_op_requested": PayloadContract("An upstream propose/check/advance queued for the LIVE engine that serves the lane.", required=('action_id', 'op', 'request_hash'), optional=('body', 'proposal_id', 'request_path')),
    "lane_armed": PayloadContract("A live engine armed the upstream lane: the mode it serves until it restarts, and why, with the caps it enforces.", required=('author', 'mode', 'reason'), optional=('advances_per_hour', 'author_usd_cap')),
    "lane_authored": PayloadContract("The upstream author settled one source lifecycle: drafted, declined, skipped, failed, or its rebase conflicted.", required=('action_id', 'outcome', 'source_node_id', 'track'), optional=('code', 'conflicts', 'cost_usd', 'hunk_hashes', 'reason', 'rebased_from', 'source_action_id')),
    "upstream_hint_issued": PayloadContract("The bounded notice the live engine issued to the Developer sessions at work after a base advance.", required=('advance_seq', 'hint_id', 'kind', 'proposal_id', 'sessions', 'text'), optional=('source_node_id',), stored_whole=True),
    "upstream_auto_set": PayloadContract("The operator's kill switch for every automatic upstream step of a live run.", required=('enabled',), optional=('reason',), stored_whole=True),
    "lane_held": PayloadContract("An automatic upstream step held back: at a cap (hourly advances, the author's budget) or for good (`refused:<code>`).", required=('op', 'reason'), optional=('proposal_id',)),
    "upstream_hint_delivered": PayloadContract("A Developer session heard an upstream notice at a turn boundary: its tool loop's, or an external agent's own hook (`channel`).", required=('hint_id', 'session'), optional=('channel', 'node_id')),
    "lane_op_done": PayloadContract("The live engine settled a queued upstream operation; the lane's own rows carry what it did.", required=('idx', 'op', 'outcome'), optional=('action_id', 'code', 'seq')),
    "ablate": PayloadContract(
        "One ablation of the champion's code: which blocks were removed and what each removal cost the metric.",
        required=("generation", "impacts", "parent_id"),
        optional=(
            "ablation_id", "attempt", "blocks", "eval_seconds", "mode", "signed_impacts", "skipped",
            "superseded", "top_block"
        ),
        stored_whole=True,
    ),
    "agent_checkpointed": PayloadContract(
        "An agentic role's mid-loop checkpoint: the turn, the plan it works from, the todo updates it just made.",
        required=("label", "plan", "plan_updates", "todos", "turn"),
        optional=("external_telemetry", "external_work_state", "work_intents"),
    ),
    "agent_decision": PayloadContract(
        "The unified agent's pick of the next action, beside the legal set it was offered.",
        required=("at_node", "chosen", "legal", "rationale", "recommended"),
        optional=(),
        stored_whole=True,
    ),
    "agent_phase_completed": PayloadContract(
        "One agentic phase ended: how it exited, its turns, seconds and tokens, and which cutoff "
        "or no-progress rule stopped it.",
        required=("exit", "label", "plan_updates", "seconds", "turns"),
        optional=("cutoff", "stuck_detail", "stuck_rule", "tokens", "tokens_unreported"),
    ),
    "agent_phase_started": PayloadContract(
        "One agentic phase began: its label, tool surface and the turn/time/token budget it was "
        "given.",
        required=("emit", "label", "max_turns", "time_budget_s", "tools"),
        optional=("token_budget",),
    ),
    "agent_validated": PayloadContract(
        "The Developer's self-validation over a build: which checks ran, whether it shipped, after how many attempts.",
        required=(),
        optional=(
            "attempt", "attempts", "checks", "fell_back", "generation", "node_id", "ok",
            "shipped_ok"
        ),
    ),
    "annotation": PayloadContract(
        "An operator note pinned to one node.",
        required=("text",),
        optional=("node_id",),
    ),
    "applied_params_backfilled": PayloadContract(
        "What the configuration that actually RAN assigned to the declared params, read back off the workdir.",
        required=(
            "applied_params", "generation", "node_id", "read_at", "unrecoverable",
            "workdir_digest"
        ),
        # `attempt` since review 2026-09-22 (EVT-09): the handler now binds `generation` through
        # `replay._generation_matches`, whose shared reader also knows the legacy terminal alias —
        # the read scan follows that helper, as it does for every other generation-fenced row.
        optional=("attempt",),
    ),
    "approval_granted": PayloadContract(
        "The operator ratified the node the run paused on (HITL).",
        required=("generation", "node_id"),
        optional=("attempt",),
    ),
    "approval_requested": PayloadContract(
        "The run paused for a human decision about one node, at a named log position.",
        required=("after_seq", "generation", "metric", "node_id"),
        optional=("attempt",),
    ),
    "asha_rank": PayloadContract(
        "One ASHA tick's ranking of a running node against its comparable population.",
        required=(
            "comparable_population", "direction", "endpoint_underperforming", "generation",
            "intermediate", "kill_comparable", "node_id", "population", "quantile",
            "resource_underperforming", "underperforming"
        ),
        # The conditional `.update()` in `asha_monitor.py`, invisible to a target-only scan.
        optional=("checkpoint_id", "resource", "resource_key", "source", "stop_refusal"),
    ),
    "asha_verdict": PayloadContract(
        "The ASHA judge's call on a persistently underperforming node: stop or spare, with confidence.",
        required=(
            "comparable_population", "confidence", "direction", "generation", "intermediate",
            "kill", "node_id", "quantile", "reason", "status", "stop_decided", "under_streak"
        ),
        optional=("confidence_valid", "kill_superseded_by", "resource", "resource_key",
                  "train_monitor_status"),
    ),
    "belief_admission": PayloadContract(
        "How many researcher-proposed beliefs one proposal turn offered and how many the board admitted.",
        required=(
            "admitted", "blank", "board_read", "capped", "proposed", "repeated", "restated",
            "shape"
        ),
        optional=(),
    ),
    "best_confirmed": PayloadContract(
        "The champion the run confirmed by re-evaluation, and whether that confirmation was significant.",
        required=("generations", "node_id", "search_epoch", "significant"),
        optional=("attempt", "generation", "objective_key"),
    ),
    "budget": PayloadContract(
        "The finalization budget receipt: wall clock, in-process seconds, evaluation seconds and node count.",
        required=(),
        optional=(
            "elapsed_s", "eval_s", "finalize_scope", "finish_seq", "nodes", "process_s",
            "speculation"
        ),
    ),
    "budget_extend": PayloadContract(
        "An operator raising a live run's node, time, eval-spec (`eval_timeout`) or parallelism budget.",
        required=(),
        optional=(
            "add_nodes", "eval_parallel", "eval_timeout", "llm_parallel", "max_eval_seconds",
            "max_parallel", "max_seconds", "parallel_build", "timeout"
        ),
    ),
    "card_added": PayloadContract(
        "A research Card minted into durable inventory: its id, statement and the action it owns.",
        required=(),
        optional=(
            "action", "at_node", "concepts", "footprint", "generation", "id", "idea", "node_id",
            "ownership_receipt", "parent_card_id", "parent_generations", "parent_id",
            "parent_ids", "rationale", "rationale_full", "scored_against", "scored_against_empty",
            "scored_against_generation", "source", "statement", "steering_context"
        ),
        # NOT whole (review 2026-09-22, EVT-05): `_on_card_added` keeps the BOUNDED receipt
        # `card_ledger._bounded_card_added_receipt` builds, and an unknown key reaches no state —
        # the store probe in `tests/test_event_payload_contract.py` folds one and looks.
    ),
    "card_auto_dropped": PayloadContract(
        "The engine dropped a Card as a lifecycle effect, with the reason (`dropped_by=engine`).",
        required=("dropped_by", "id", "reason"),
        optional=("by",),
    ),
    "card_build_attempted": PayloadContract(
        "One dispatch attempt for a Card's build, indexed so a repeat is visible instead of silently re-issued.",
        required=("card_id", "generation", "index"),
        optional=(),
    ),
    "card_build_done": PayloadContract(
        "A Card's build finished: the node it produced, or the reason it was skipped.",
        # REQUIRED NAMED `error` / `eval_seconds` / `reason` — three of `node_failed`'s columns
        # that this type's ONE writer (`engine/speculation.py`'s card-build lane) has never
        # written. A fabricated `required` could not fail: `test_required_keys_are_written_by_
        # every_literal_writer` skips a type with no writer row, and this payload is a `Name` the
        # scan could not resolve. What IS always written is the pair below; `skipped_reason` is
        # written on the skip branch, is named in this row's own prose, and had no declaration.
        required=("card_id", "generation"),
        # `index`: the queue position this row closes, written only when it is not the head — a
        # build that finished before one opened earlier (several producers). Absent = the head.
        # `producer_cancelled`: True when this skip closed a request whose build was STILL RUNNING
        # in the writing process, which the close then cancelled (doc 68 68.7). Absent = no live
        # build was stopped (or a row written before the key existed).
        optional=("index", "node_id", "producer_cancelled", "skipped", "skipped_reason",
                  "speculative"),
    ),
    "card_build_requested": PayloadContract(
        "The durable selection-and-compute gate for one Card's build.",
        required=("card_id", "generation"),
        optional=(),
    ),
    "card_dropped": PayloadContract(
        "The operator stopped a Card (server-stamped).",
        required=("id",),
        optional=("actor_kind", "by", "dropped_by", "reason"),
    ),
    "card_edited": PayloadContract(
        "The operator rewrote a Card's display statement or a research question's concepts.",
        required=("id",),
        optional=("actor_kind", "concepts", "source", "statement"),
    ),
    "card_enriched": PayloadContract(
        "A Card's novelty / cross-run / footprint delta (last write by seq wins).",
        required=(),
        # THE FOUR FENCE KEYS AND THE TEN THE FOLD ACTUALLY READS. Until 2026-09-08 this row
        # declared the fence alone, while `replay_cards.py::_on_card_enriched` copied a ten-name
        # allow-list out of the payload — so the contract, and the generated
        # `docs/guide/event-reference.md` page built from it, published a four-key event whose
        # handler reads fourteen. That is the dead-reader class this table exists to convict,
        # inverted: the reader was alive and the declaration was short. It survived because
        # `tests/test_event_payload_contract.py` can only enumerate LITERAL `store.append(EV_X,
        # {...})` payloads, and every writer of this one builds its dict in a variable or a splat
        # (`engine/research_cadence.py` appends it with `**delta`), which the module's own comment
        # already concedes is the scan's blind spot.
        optional=("claim_refs", "concept_tags", "confidence", "cross_run_prior", "footprint",
                  "foresight_rank", "generation", "id", "lesson_refs", "node_id",
                  "novelty_verdict", "proposal_ref", "research_origin", "steering_context"),
        # NOT whole (review 2026-09-22, EVT-05): the handler copies the allow-list above into one
        # bounded candidate per field; an unknown key is never kept.
    ),
    "claim_reviewed": PayloadContract(
        "Explicit logical premises and authored assessment bound to native own-evidence receipts; advisory only.",
        required=("actor_kind", "review"),
    ),
    "card_merged": PayloadContract(
        "Alias Cards folded into a canonical one, with the seq that decided the edge.",
        required=("aliases", "canonical", "merged_by", "source_event_seq"),
        optional=("statement",),
    ),
    "card_ranked": PayloadContract(
        "The board's priority order over the Cards, with per-Card confidence and reason.",
        required=(),
        optional=("at_node", "confidence", "order", "ranked", "reason"),
    ),
    "card_ranking_staged": PayloadContract(
        "The foresight rankings a staged Card's proposal made, held for the node the Card becomes.",
        required=("at_node", "card_id"),
        optional=("foresight", "hyp_priority"),
    ),
    "card_filed": PayloadContract(
        "The operator filed one Card under a research question, or un-filed it (server-stamped).",
        required=("id", "parent_card_id"),
        optional=("actor_kind", "source"),
    ),
    "card_reopened": PayloadContract(
        "The operator resumed a dropped Card (server-stamped).",
        required=("id",),
        optional=("actor_kind", "by", "dropped_by", "reason"),
    ),
    "card_reprioritized": PayloadContract(
        "The operator moved one Card's priority.",
        required=("id",),
        optional=("actor_kind", "pinned", "priority", "source"),
    ),
    "card_resource_pinned": PayloadContract(
        "The operator pinned one Card's GPU footprint.",
        required=("id",),
        optional=("actor_kind", "gpu_mem_mib", "gpus", "pinned", "source"),
    ),
    "command_ack": PayloadContract(
        "The engine folded one server command intent — the causal ack that closes it.",
        required=("command_id", "event_seq"),
        # `drain_only`: the acking engine is a DRAIN (doc 68 68.3b); absent on every other engine's
        # ack. `deferred`: that drain did not SERVE the intent (`engine/run_boundary.py::
        # DRAIN_SERVED_INTENTS`) — its durable queue waits for the search that follows.
        optional=("deferred", "drain_only"),
    ),
    # THE THREE COMMENT ROWS DESCRIBE WHAT THE LOG CARRIES, not what a caller may send (review
    # 2026-09-22, EVT-05). `serve/control_validation.py::_normalize_comment_created` and
    # `_normalize_comment_revision` BUILD the stored payload — minting `comment_id`, `actor_kind`
    # and `version`, and turning the request's `expected_version` into `base_version`/`version` —
    # and `events/comment_projection.py::apply_comment_event` reads exactly those. These rows had
    # been written from the request allow-list, so `expected_version` was declared on two types
    # that never carry it while the five keys the reducer requires were missing: stripping the
    # undeclared keys from a real comment log folded to NO comments. The static read scan could
    # not see it (the handler hands the reducer the EVENT, not `d`), so the check is driven:
    # `tests/test_event_payload_contract.py` builds the payloads with the real normalizers,
    # strips them to these rows and folds.
    "comment_created": PayloadContract(
        "An operator comment on one node, at that node's generation.",
        required=("node_id",),
        optional=("actor_kind", "comment_id", "node_generation", "text", "version"),
    ),
    "comment_edited": PayloadContract(
        "A new revision of one comment, compare-and-swapped against the version the author saw.",
        required=("comment_id",),
        optional=("actor_kind", "base_version", "node_generation", "node_id", "text", "version"),
    ),
    "comment_resolution_changed": PayloadContract(
        "One comment's resolved flag moved, compare-and-swapped against the version the author saw.",
        required=("comment_id",),
        optional=("actor_kind", "base_version", "node_generation", "node_id", "resolved",
                  "version"),
    ),
    "concept_consolidation": PayloadContract(
        "A concept-vocabulary consolidation: which ids were renamed into which.",
        required=("mode", "rename"),
        optional=(),
    ),
    "concept_coverage_snapshot": PayloadContract(
        "The concept-coverage gate's snapshot at one node, and which of its rules fired.",
        required=(),
        optional=(
            "at_node", "current_axis", "current_streak", "directive", "experiments", "fired",
            "locked_axis", "projection_token", "recent_axis", "streak", "tag_mode", "top_concept",
            "top_concept_frac", "uncovered_axes", "uncovered_key"
        ),
    ),
    "concept_edge": PayloadContract(
        "Edges added to the concept graph, and the mode that derived them.",
        required=("edges", "mode"),
        optional=("actor_kind",),
    ),
    "concept_lens_completed": PayloadContract(
        "A paid concept-lens projection's terminal: the validated spec, or an authoritative decline.",
        required=(
            "generation", "lens_request_id", "outcome", "reason", "request_digest",
            "resolution", "resolution_id"
        ),
        optional=(),
    ),
    "concept_lens_failed": PayloadContract(
        "A concept-lens attempt that failed before any provider call — retry-safe, no projection written.",
        required=(),
        optional=("error_kind", "generation", "lens_request_id", "request_digest"),
    ),
    "concept_lens_started": PayloadContract(
        "The durable idempotency claim for one paid concept-lens projection.",
        required=(),
        optional=("generation", "lens_request_id", "request_digest"),
    ),
    "concept_tag_edited": PayloadContract(
        "The operator re-tagged one node's concepts; the classifier cadence must not clobber it.",
        required=("node_id",),
        optional=("concepts", "node_generation"),
    ),
    "confirm_done": PayloadContract(
        "The fulfillment receipt for one `force_confirm` request.",
        required=("generation", "node_id"),
        optional=("attempt",),
    ),
    "confirm_eval": PayloadContract(
        "One seed of a champion-confirmation re-evaluation, with its metric and eval seconds.",
        required=("eval_seconds", "generation", "metric", "node_id", "seed"),
        optional=("attempt", "error", "objective_key", "protocol_profile", "reason", "superseded"),
    ),
    "coverage_snapshot": PayloadContract(
        "The search's coverage snapshot at one node.",
        required=(),
        optional=(
            "at_node", "dominant_theme_frac", "niches", "nodes", "operators",
            "projection_token", "recent_dominant_frac", "theme_entropy", "themes", "top_themes"
        ),
        stored_whole=True,
    ),
    "cross_run_prior": PayloadContract(
        "Concepts of this proposal a SIMILAR earlier run already tried, and how those runs went.",
        required=(),
        optional=(
            "concept_source", "literature", "matched_concepts", "prior_runs",
            "prior_runs_complete", "prior_runs_omitted", "prior_runs_total", "stance", "v"
        ),
        stored_whole=True,
    ),
    "data_leakage": PayloadContract(
        "The deterministic leakage scan's verdicts over the task's data.",
        required=("leak", "verdicts"),
        optional=(),
        stored_whole=True,
    ),
    "data_profiled": PayloadContract(
        "The task's data profile: the columns the bounded profiler read.",
        required=("columns",),
        optional=(),
    ),
    "data_provenance": PayloadContract(
        "Where each of the task's declared data assets came from.",
        required=("assets",),
        optional=(),
        stored_whole=True,
    ),
    "data_shift": PayloadContract(
        "How far the deployment sample the task declares is from the training one, per column.",
        required=("checked", "columns", "detector", "n_columns", "n_shifted", "only_current",
                  "only_reference", "shift", "source"),
        optional=(),
    ),
    "deep_research": PayloadContract(
        "An operator request for a deep-research pass — the intent itself, with no payload.",
        required=(),
        optional=(),
        stored_whole=True,
    ),
    "deps_declared": PayloadContract(
        "The dependency directives a task declared, what the resolver pinned, and what it dropped.",
        required=(
            "action", "command", "digest", "directives", "dropped", "env_delta", "file",
            "observed", "pin_count", "pins", "pins_truncated", "root"
        ),
        optional=(),
    ),
    "deps_installed": PayloadContract(
        "The packages one evaluation installed and how they resolved.",
        required=("generation", "node_id", "packages", "resolved", "round"),
        optional=("eval_seconds", "source"),
    ),
    "diversity_archive": PayloadContract(
        "The finalization snapshot of the diversity archive.",
        required=(),
        optional=("elites", "finalize_scope", "finish_seq", "niches", "resolution"),
        stored_whole=True,
    ),
    "drift_unavailable": PayloadContract(
        "Why the run could not compare its environment against the one it started in.",
        required=("reason",),
        optional=(),
    ),
    "code_snapshot": PayloadContract(
        "A materialized lifecycle's code as a commit in the run's private code repository, with its "
        "base commit and changed paths (doc 79).",
        required=("generation", "node_id", "repo", "seed_event_seq", "source", "status", "version"),
        optional=("base", "changed", "changed_count", "co_parents", "commit", "merge_parents",
                  "message", "reason", "ref", "repair_of", "stats"),
    ),
    "effective_config": PayloadContract(
        "Hyperparameter values one evaluation actually ran with, by source, and their mismatches "
        "with the node's declared params (doc 79).",
        required=("generation", "node_id", "version"),
        optional=("by_stage", "checked", "conflicts", "declared", "effective", "mismatches",
                  "sources_read", "unknown", "values"),
    ),
    "effective_train_batch": PayloadContract(
        "What the training process itself recorded as the batch it ran at, read off the node's own "
        "workdir at the metric read.",
        required=("disagree", "generation", "node_id", "read_at", "readings", "train_batch_size"),
        optional=("files_seen", "truncated"),
    ),
    "env_changed": PayloadContract(
        "A resume observed that the Python/library environment differs from the one the run started in.",
        required=("now", "was"),
        optional=(),
    ),
    "eval_attempt_withheld": PayloadContract(
        "A pause, a stop or an infra_unavailable pause withheld a lifecycle's evaluation; its seconds, for its next terminal.",
        required=("at", "attempt", "eval_seconds", "generation", "node_id", "reason"),
        # `fault` + `occupant`: the box fault that withheld it, when it was a FULL run directory
        # (`runtime/infra_probe.py::RUN_DIR_FULL`) — read back as "this lifecycle already met one"
        # (`engine/evaluate.py::run_dir_full_met`) — and the largest node workdir measured then.
        optional=("executor_receipt", "fault", "occupant"),
    ),
    "artifact_synced": PayloadContract(
        "The operator's eval.artifact_sync command ran over a node's workdir after its terminal.",
        required=("command", "exit_code", "generation", "node_id", "seconds", "stderr_tail",
                  "timed_out"),
        optional=("skipped", "sync_id", "workdir_changed"),
    ),
    "artifact_sync_started": PayloadContract(
        "The operator's eval.artifact_sync command is about to run over a node's workdir; its "
        "artifact_synced row closes it.",
        required=("generation", "node_id", "sync_id"),
        optional=(),
    ),
    "track_requested": PayloadContract(
        "An operator queued a declared eval.tracks evaluation over settled nodes of a live run.",
        required=("node_ids", "track"),
        optional=(),
    ),
    "track_done": PayloadContract(
        "The engine finished a queued track request; its measurements are extra_metrics_imported rows.",
        required=("idx", "track"),
        optional=("failed", "recorded", "refused"),
    ),
    "extra_metrics_imported": PayloadContract(
        "An operator imported metrics measured after the run for one node, beside its live ones.",
        required=("extra_metrics", "generation", "imported_at", "node_id", "source"),
        optional=("attempt", "precision_decimals"),   # `attempt`: read by `_generation_matches`
    ),
    "eval_canary_finished": PayloadContract(
        "The eval canary's result: whether the node's stage chain survived the task's tiny slice.",
        required=("attempt", "code_digest", "eval_seconds", "generation", "node_id", "passed"),
        # `retry` (1) marks the one re-run at twice the cap after a clock kill (doc 69 69.10);
        # `near_cap` a PASS that used >= 75 % of its cap. Both written only when true.
        # `implicit` ("sandboxed"): the operator-enabled smoke for a task declaring no canary
        # (doc 78 leftover, 2026-10-14); `inconclusive`: that smoke died on a REFUSED WRITE, so it
        # passed without a verdict and the full eval decided.
        optional=("equivalence_digest", "error", "exit_code", "failed_stage", "implicit", "inconclusive", "log_dir",
                  "near_cap", "retry", "timed_out"),
    ),
    "eval_canary_started": PayloadContract(
        "An eval canary is about to run the node's stage chain on the task's tiny slice.",
        required=("attempt", "code_digest", "generation", "node_id", "timeout"),
        optional=("equivalence_digest", "implicit", "retry"),
    ),
    "eval_invocation_claimed": PayloadContract(
        "One paid evaluation attempt is about to invoke the evaluator, under a reconciliable id.",
        required=("attempt", "generation", "invocation_id", "node_id"),
        # Written only when TRUE (an absent key is not the same fact as a false one): this attempt
        # re-invokes an evaluator whose previous invocation of the SAME id never settled.
        # `canary_ran` is written on every claim since crit_v57 (true or false; absent = an older
        # claim): whether THIS attempt ran an eval canary of its own, which its settle carries.
        optional=("after_interrupted_attempt", "canary_ran", "executor_contract"),
    ),
    "eval_invocation_recovered": PayloadContract(
        "An ok-settled invocation with no terminal, on resume: finalized from its evidence, or re-run "
        "and why.",
        required=("action", "attempt", "generation", "invocation_id", "node_id"),
        optional=("reason", "source"),
    ),
    "eval_invocation_settled": PayloadContract(
        "That evaluator invocation returned, with the outcome and the seconds it charged.",
        required=("attempt", "eval_seconds", "generation", "invocation_id", "node_id", "outcome"),
        # `result` rides an `ok` settle only: the parsed result the terminal is written from, so a
        # process that dies before that terminal does not cost the evaluation (`settled_recovery`).
        optional=("cost_evidence", "execution_timing", "executor_receipt", "reconciled_for_invocation", "result"),
    ),
    "eval_noise_floor": PayloadContract(
        "The repeated-seed spread of ONE candidate's metric: the run's own evaluation noise floor.",
        required=("generation", "mean", "metrics", "n", "node_id", "profile", "search_metric",
                  "seeds", "sem", "spread", "std"),
        optional=("mid_search", "protocol_mixed", "protocol_profile", "reason"),
    ),
    "eval_noise_seed": PayloadContract(
        "One repeat of that candidate's evaluation, with its seed, metric and eval seconds.",
        required=("eval_seconds", "generation", "metric", "node_id", "seed"),
        optional=("protocol_profile", "superseded"),
    ),
    "finalization_finished": PayloadContract(
        "The wrap-up for one finish (keyed by that finish's seq) completed.",
        required=("finish_seq",),
        optional=(),
    ),
    "finalize_step": PayloadContract(
        "One replay-safe step gate inside a single logical finalization.",
        required=(),
        optional=("after_seq", "finish_data", "finish_report_planned", "outcome", "scope", "step"),
    ),
    "force_ablate": PayloadContract(
        "The operator asked for an ablation of one node.",
        required=("node_id",),
        optional=("attempt", "generation"),
    ),
    "force_confirm": PayloadContract(
        "The operator asked for a confirmation re-evaluation of one node.",
        required=("node_id",),
        optional=("attempt", "generation"),
    ),
    "foresight_selected": PayloadContract(
        "The pre-execution foresight pick among candidate actions, with its confidence.",
        required=(),
        # The pick's own keys, declared 2026-09-29: the payload is the role's telemetry dict
        # (`search/foresight.py::ForesightPanelResearcher.propose`, `search/best_of_n.py`) spread
        # beside `node_id`, which the writer scan cannot resolve, so only the three the fold reads
        # had rows. `alternatives` (per candidate: produced by CONTINUING candidate 1's research
        # session, `Settings.foresight_alternatives`) and `card_id` (the pick was made in the
        # card-staging lane and published when the Card's node was created) joined that day.
        optional=("alternatives", "attempt", "candidates", "card_id", "chosen", "confidence",
                  "confidence_source", "generation", "k", "kind", "method", "n", "node_id",
                  "novelty_stance", "order", "reason"),
    ),
    "fork": PayloadContract(
        "The operator asked to branch a new node from an existing one.",
        required=("from_node_id",),
        optional=("attempt", "generation"),
        stored_whole=True,
    ),
    "fork_done": PayloadContract(
        "The fulfillment receipt for one `fork` request, indexed into the request queue.",
        required=("from_node_id", "generation", "idx"),
        optional=("skipped",),
    ),
    "fork_unfulfilled": PayloadContract(
        "A `fork` request the engine could not serve — recorded instead of silently dropped.",
        required=("from_node_id", "generation", "idx"),
        optional=(),
    ),
    "operator_request_parked": PayloadContract(
        "A queued fork / inject / forced ablation waits for a node slot: the node budget is spent; "
        "add_nodes admits it.",
        # `request` is fork | inject | ablate; a fork or an inject is named by its queue position
        # `idx`, a forced ablation by the lifecycle it ablates (`node_id` + `generation`).
        # `reserved` = node ids already reserved, `held_by_card_requests` = future slots open Card
        # build requests own, `limit` = the hard node ceiling; `detail` is the engine's own sentence.
        required=("detail", "held_by_card_requests", "limit", "reason", "request", "reserved"),
        optional=("generation", "idx", "node_id"),
    ),
    "full_retrain_charged": PayloadContract(
        "A repair that forced a full retrain, and the evaluation budget it spent.",
        required=("attempt", "generation", "node_id", "spent"),
        optional=(),
    ),
    "hint": PayloadContract(
        "An operator direction; legacy `replace` swaps all, scoped IDs retain explicit retirement.",
        required=("text",),
        optional=("directive_id", "replace", "review_nomination", "source", "status", "supersedes", "topic"),
        stored_whole=True,
    ),
    "holdout_evaluated": PayloadContract(
        "The node's number on the agent-invisible holdout split, beside the search metric and their gap.",
        required=("gap", "generation", "metric", "n_holdout", "node_id", "search_epoch"),
        # `program_sha256`: the digest of the operator's WITHHELD scorer program, on the rows whose
        # `protocol` is `holdout_scorer` (doc 52 row 10a slice (b)) — the same receipt the consistent
        # scorer writes to `metric_provenance.host_scorer`, so "the same unseen scorer for every
        # leader" stays checkable after the fact. Absent on every other protocol and on every log
        # written before it (reader-side default, invariant #5).
        # `eval_seconds`: what the withheld scorer or the private grade cost (review 2026-09-22,
        # ENG2-15), charged once per (node, generation, epoch) into the `holdout` budget bucket by
        # `replay.py::_on_holdout_evaluated`. Absent on the partition re-score and on every log
        # written before it, which therefore charges nothing (invariant #5).
        # `partition_disclosed`: `false` on the rows that scored none of the engine's hidden
        # partition — the private grade and the withheld scorer (doc 68 68.3d) — so a reopen after
        # them re-carves no split and re-measures no incumbent. Absent = it did (every older row).
        optional=(
            "attempt", "disclosure_id", "eval_seconds", "gate_receipt_sha256", "lockbox_status",
            "partition_disclosed", "program_sha256", "protocol"
        ),
    ),
    "host_grading": PayloadContract(
        "The host-side scorer's grade over the candidate's predictions.",
        required=("predictions", "scorer"),
        optional=("competition", "n_hidden", "n_labels", "protocol"),
        stored_whole=True,
    ),
    "hypothesis_added": PayloadContract(
        "A research hypothesis on the board — operator-authored, or engine-written after a deep-research pass.",
        required=("source", "statement"),
        optional=("at_node", "concept_tags", "concepts", "id", "parent_belief_id"),
    ),
    "hypothesis_concepts": PayloadContract(
        "The concept ids one hypothesis was tagged with, against a named vocabulary.",
        required=("at_vocab", "concepts", "hyp_id", "mode"),
        optional=(),
    ),
    "hypothesis_merged": PayloadContract(
        "Alias hypotheses folded into a canonical one.",
        required=("aliases", "at_node", "canonical", "statement"),
        optional=(),
    ),
    "hypothesis_merge_reviewed": PayloadContract(
        "An external agent reviewed one exact open-belief board for duplicate hypotheses.",
        required=("action_id", "aliases", "board_sha256", "canonical", "decision",
                  "reason", "statement"),
        optional=(),
    ),
    "hypothesis_ranked": PayloadContract(
        "The board's priority order over the open hypotheses, with confidence.",
        required=(),
        optional=("attempt", "generation", "node_id", "order"),
        stored_whole=True,
    ),
    "hypothesis_updated": PayloadContract(
        "One hypothesis's status moved.",
        required=("id",),
        optional=("status",),
    ),
    "inject_done": PayloadContract(
        "The fulfillment receipt for one `inject_node` request.",
        required=("idx",),
        optional=("cancellation",),
    ),
    "inject_failed": PayloadContract(
        "An `inject_node` request that could not be materialized, with the reason.",
        required=("error", "idx", "reason"),
        optional=("cancellation",),
    ),
    "inject_node": PayloadContract(
        "An operator-authored node: its idea and code, or a branch of an existing (possibly foreign) node.",
        required=(),
        # `source_run`/`source_node` are NOT here although a caller may send them: they are the
        # cross-run import's INPUTS, popped by `_normalize_inject_node` and resolved into `origin`
        # (`control_validation._INJECT_IMPORT_FIELDS`), so no inject_node row carries them. They
        # were declared from the request allow-list, the same misreading as the comment rows
        # (review 2026-09-22, EVT-05).
        optional=(
            "code", "code_commit", "deleted", "expected_evaluator_digest", "files", "forked_from", "idea", "job_role", "node_kind",
            "origin", "parent_generations", "parent_id", "parent_ids", "uses", "uses_attempts"
        ),
        stored_whole=True,
    ),
    "lessons_distilled": PayloadContract(
        "The lessons one distillation pass drew from this run's node pairs.",
        required=("at_node", "count", "lessons", "pairs", "trigger"),
        optional=(),
        stored_whole=True,
    ),
    "lessons_reconciled": PayloadContract(
        "A re-evaluation changed an outcome; this run's lessons citing it were retired and "
        "re-derived (`reason`: why none were).",
        required=("at_node", "derivation", "lessons", "n_added", "n_retired", "pairs", "reflect"),
        # `reason`: only when nothing was retired — why (`lessons_reconcile.py::
        # RECONCILE_NOTHING_RETIRED`, doc 69 69.15).
        optional=("reason",),
    ),
    "lessons_refreshed": PayloadContract(
        "The cross-run lesson store was re-read at a node, and whether it changed.",
        required=("at_node",),
        optional=("changed", "chars", "error", "skipped"),
        stored_whole=True,
    ),
    "lessons_store_unavailable": PayloadContract(
        "The lesson store could not be read this cadence; the next one retries the same unread store.",
        required=("error", "mode"),
        optional=("count", "phase"),
    ),
    "literature_retrieved": PayloadContract(
        "The papers one deep-research pass READ, beside the memo it produced.",
        required=("at_node", "items"),
        optional=("memo_id",),
    ),
    "llm_cost": PayloadContract(
        "The finalization roll-up of the run's provider spend.",
        required=(
            "calls", "completion_tokens", "cost", "priced_calls", "prompt_tokens",
            "total_tokens"
        ),
        # `cached_tokens`: the provider's prompt-cache hits, only when the ledger holds some (doc 69
        # 69.32; `engine/finalize.py::emit_llm_cost`).
        optional=("cached_tokens", "finalize_scope", "finish_seq"),
        stored_whole=True,
    ),
    "llm_usage": PayloadContract(
        "One sanitized provider-call delta, folded cumulatively into the run's durable ledger.",
        required=(),
        # EVERY COLUMN `sanitize_usage_delta` EMITS, not two of them. The row declared
        # `priced_calls` and `usage_id` alone while the writer (`engine/costs.py::_payload`) spreads
        # the whole sanitized delta and the fold (`replay_journals.py::_clean_llm_totals`) reads
        # all five missing ones — so `docs/guide/event-reference.md` described the run's cost
        # ledger as carrying no cost and no tokens. Optional rather than required:
        # `_row_priced_calls` already establishes that a log written before a counter existed
        # omits it.
        # `cached_tokens` (doc 69 69.32) is SPARSE: `sanitize_usage_delta` writes it only when the
        # provider reported prompt-cache hits, at most the row's `prompt_tokens`.
        optional=("cached_tokens", "calls", "completion_tokens", "cost", "priced_calls",
                  "prompt_tokens", "total_tokens", "usage_id"),
        # NOT whole (review 2026-09-22, EVT-05): only the six sanitized counters (and the sparse
        # `cached_tokens`) are added into the ledger (`replay_journals.py::_on_llm_usage`). It is
        # `llm_cost`, the legacy SUMMARY row, whose extra keys ride into `RunState.llm_cost` — that
        # row stays whole.
    ),
    "log_repaired": PayloadContract(
        "The `looplab repair-log` receipt for a rewritten torn log: what was dropped, and where the backup is.",
        required=("backup", "corrupt_line", "dropped_lines", "good_records", "ts"),
        optional=(),
    ),
    "memory_read": PayloadContract(
        "One memory / cross-run / skill tool call: the rows it showed and the digest of the exact bytes the role saw.",
        required=("args", "invocation_id", "result_chars", "result_sha256", "rows", "tool"),
        optional=("source",),          # written by `data["source"] = …` after the literal
    ),
    "metric_retarget": PayloadContract(
        "An operator made a declared extra metric the objective every node is ranked by (`key: null`: the task's own again).",
        required=("key",),
        optional=("direction", "goal"),
    ),
    "node_abort": PayloadContract(
        "The operator aborted one node.",
        required=("node_id",),
        optional=("attempt", "generation", "reason"),
    ),
    "node_build_delta": PayloadContract(
        "A build byte-identical to another node's — the duplicate is surfaced, never refused.",
        required=("generation", "identical_to", "node_id", "parent_ids", "source_digest"),
        optional=(),
    ),
    "node_building": PayloadContract(
        "A node id was reserved and its build started; `node_created` clears the marker.",
        required=("node_id", "operator", "parent_ids"),
        optional=("attempt", "card_build_generation", "card_id", "generation", "speculative"),
    ),
    "node_concepts": PayloadContract(
        "The concept ids one node was tagged with, by which mode, against a named vocabulary.",
        required=("at_vocab", "concepts", "generation", "mode", "node_id"),
        optional=("at_pending", "attempt"),
        # NOT whole (review 2026-09-22, EVT-05): the fold keeps a bounded membership plus two
        # receipts; the payload object itself reaches no state.
    ),
    "node_confirmed": PayloadContract(
        "A node's confirmation statistics over its seeds (mean, std).",
        required=("generation", "mean", "node_id", "seeds", "std"),
        optional=("attempt", "objective_key", "protocol_mixed", "protocol_profile"),
    ),
    "node_created": PayloadContract(
        "A node exists: its idea, the code and files the Developer wrote, and its parents.",
        required=("code", "files", "idea", "node_id", "operator", "parent_ids"),
        optional=(
            "attempt", "base_selector", "card_build_generation", "code_commit", "deleted",
            "eval_start_boundary", "expected_evaluator_digest",
            "footprint_finalized", "forked_from", "generation", "job_role", "materialize_aborted_intent",
            "model_arm", "node_kind", "origin", "parent_generations", "protocol_version",
            "research_origin", "seed", "simplified", "speculative", "uses", "uses_attempts"
        ),
    ),
    "node_eval_started": PayloadContract(
        "A node's evaluation was dispatched — the promise `node_created`'s eval-start boundary made.",
        required=("generation", "node_id"),
        optional=("attempt",),
    ),
    "evidence_invalidated": PayloadContract(
        "An operator withdrew one immutable evidence identity from decision and publication use.",
        required=("reason", "subject"),
        optional=(),
    ),
    "node_evaluated": PayloadContract(
        "A node's terminal: its metric, the trials behind it, its secondary metrics and any trust violations.",
        required=(
            "eval_seconds", "extra_metrics", "generation", "metric", "node_id", "stdout_tail",
            "trials", "violations"
        ),
        optional=(
            "activation", "attempt", "executor_receipt", "extra_metrics_direction", "extra_metrics_omitted",
            "extra_metrics_provenance", "metric_provenance", "resource_curve", "runtime_builds", "self_metric",
            "stderr_tail", "task_metric"
        ),
    ),
    "node_failed": PayloadContract(
        "A node's other terminal: why the evaluation produced no number, and who said so.",
        required=(),
        optional=(
            "attempt", "card_id", "engine_reason", "error", "error_evidence", "eval_seconds",
            "failed_stage", "failure_forensics", "failure_signature", "finish_data",
            "finish_report_planned",
            "generation", "never_evaluated", "node_id", "reason", "reason_evidence",
            "reason_evidence_resolved", "reason_evidence_root", "reason_findings",
            "reason_hypotheses",
            "reason_override_refused", "reason_source", "reason_summary", "repair_stop", "runtime_builds", "scope",
            "step", "triage_action", "triage_rationale", "withheld_metric"
        ),
    ),
    "node_repaired": PayloadContract(
        "One repair round on a failing node: what it changed, on what evidence, and the verdict on the change.",
        required=(
            "attempt", "changed", "deleted", "error_in", "files", "generation", "node_id",
            "rationale", "stages_passed", "triage_action"
        ),
        optional=(
            "attribution", "budget_exhausted", "code", "edit_calls", "engine_reason",
            "error_evidence", "eval_seconds", "failure_forensics", "failure_signature",
            "footprint_finalized", "idea_footprint", "judge_deferred",
            "param_overrides", "reason", "reason_evidence", "reason_evidence_resolved",
            "reason_evidence_root", "reason_findings", "reason_hypotheses",
            "reason_override_refused", "reason_source",
            "reason_summary", "salvaged_metric", "unmet", "unparseable_repairs", "verified",
            "withheld_metric"
        ),
    ),
    "node_reset": PayloadContract(
        "The operator re-ran an existing node in place from a named stage.",
        required=("node_id",),
        optional=("attempt", "from_stage", "generation", "resume_inputs"),
    ),
    "node_tombstoned": PayloadContract(
        "Nodes struck from selection without deleting their history.",
        required=("node_ids",),
        optional=(),
    ),
    "node_value_estimated": PayloadContract(
        "How much a model thinks expanding one node's branch still has left, in [0, 1].",
        required=("generation", "node_id", "value"),
        optional=("action_id", "attempt", "rationale", "request_sha256"),
    ),
    "node_verified": PayloadContract(
        "The selection verifier's score for one node, over a named evidence digest.",
        required=(),
        optional=("attempt", "evidence_digest", "generation", "node_id", "score"),
    ),
    "novelty_graded": PayloadContract(
        "The graded-novelty verdict on a proposal the flat gate would have rejected.",
        required=(),
        optional=(
            "grade", "level", "literature", "rationale", "recommendation", "shared_concepts",
            "stance"
        ),
        stored_whole=True,
    ),
    "novelty_rejected": PayloadContract(
        "A near-duplicate proposal the novelty gate nudged off, with the distance that decided it.",
        required=(),
        optional=(
            "action", "distance", "generation", "kind", "literature", "node_id", "nudged",
            "original", "reason", "stance"
        ),
        stored_whole=True,
    ),
    "pause": PayloadContract(
        "The run paused — by an operator, or by the engine with a stated reason.",
        required=(),
        # `drain_builds`: the operator's `looplab stop --drain-builds` — builds already running
        # finish and commit before the engine exits. `drain_only`: the pause a drain-only resume
        # (`looplab resume --drain-only`) writes when its drain ends, done or stuck.
        # `terminal_reason` + `due`: an external harness's finish held back by its unmet obligations
        # (`orchestrator.py`, reason `external_finish_obligations_due`) — the finish that was asked
        # for and what is still owed.
        # `fault` + `occupant`: an `infra_unavailable` pause over a FULL run directory and the
        # largest node workdir then (`engine/evaluate.py::_infra_pause_row`) — what the attention
        # item names; the fold reads neither.
        optional=("attempt", "detail", "drain_builds", "drain_only", "due", "fault", "generation",
                  "node_id", "occupant", "reason", "terminal_reason"),
    ),
    "phase_progress": PayloadContract(
        "One build/eval phase started or finished — the live activity feed's row.",
        required=("phase", "stage", "status"),
        # The eval-stage cursor's closing row (`eval_stages.py::_stage_progress_fn`) says HOW the
        # stage left: `outcome` (`ok`/`failed`/`timeout`/`error`, `command_eval.BEACON_OUTCOMES`)
        # and the process `exit_code` — additive since 2026-10-14; `status` stays `finished`.
        optional=("exit_code", "outcome"),
    ),
    "plan": PayloadContract(
        "The run's PLAN artifact: how `max_nodes` was cut into seed, search and endgame reserve.",
        required=(),
        # `max_nodes` IS LOAD-BEARING: `engine/plan.py::replan` reads it back off the folded
        # `state.plan` as `planned_budget` and it is the budget-changed re-plan trigger. The row was
        # authored from the fold-read side alone, so the three keys `build_plan` returns and nothing
        # folds were simply absent — and `stored_whole` is True, which makes them undocumented
        # fields of `RunState.plan`.
        # The bounded stall episode (2026-09-27, `Settings.endgame_stall_nodes`): `endgame_end` (the
        # exclusive end `in_endgame` reads) and `champion` (the node the stall was measured against)
        # on a row that bounds one; `stall_champions` (the champions whose one episode is spent) on
        # every row after the first episode; `reopen_cause` on a `reopened` row. All LOAD-BEARING:
        # `replan` reads each back off the folded `state.plan`. A run that never enables the setting
        # writes none of them.
        # `injected` (2026-09-30, doc 69 69.25, `Settings.endgame_inject_recut`): how many
        # operator-injected nodes the reserve was cut over, on any row whose count is not 0.
        # LOAD-BEARING: `replan` re-cuts an ordinary row whose count differs from the run's.
        optional=("at_node", "champion", "endgame_end", "endgame_start", "injected", "max_nodes",
                  "node_count_basis", "phases", "reason", "reopen_cause", "reserve", "reserve_frac", "source",
                  "stall_champions"),
        stored_whole=True,
    ),
    "policy_decision": PayloadContract(
        "The search policy's pick among the legal actions, with the scores behind it.",
        required=("chosen", "reason", "scores"),
        optional=(),
    ),
    "prior_injected": PayloadContract(
        "A cross-run prior was put in front of a role at a node — the receipt the citation instrument reads.",
        required=(),
        # The last five arrive as `**receipt` from `lessons_priors.py::_pick_role_prior`, a spread
        # the writer scan reads as opaque — so they are declared from the builder by hand and the
        # type is named in `tests/test_event_payload_contract.py::OPAQUE_PAYLOAD_WRITERS`.
        # `operator` / `operator_scoped` ride the same spread and appear only on an OPERATOR-SCOPED
        # render (`Settings.lesson_operator_scope`, off by default): which action the retrieval was
        # scoped to. Both, not one — the outer key is what the row was scoped to and the receipt's own
        # copy is what the RANKING actually used, so a render that fell back is visibly different.
        # `chars`, `regime`, `operator_rejected` and `claim_decisions_unavailable` ride the same
        # spread (the last two under `Settings.lesson_prior_claim_decisions`, doc 69 69.21) and were
        # missing here until critic 2026-09-30 (F6) read the builder against this row.
        optional=(
            "at_node", "case", "chars", "claim_decisions_unavailable", "notes", "operator", "operator_notes",
            "operator_rejected", "operator_scoped", "phase", "quarantined_useless", "regime",
            "role", "rows", "source"
        ),
    ),
    "promote": PayloadContract(
        "The operator promoted one node to an alias (`champion` by default).",
        required=("node_id",),
        optional=("alias", "attempt", "generation"),
        stored_whole=True,
    ),
    "proxy_scored": PayloadContract(
        "The pre-eval proxy's score for a candidate, or its abstention when the nearest neighbour is too far.",
        required=("abstained", "generation", "nearest", "node_id", "score", "skipped"),
        optional=("attempt",),
    ),
    "readmodel_skipped": PayloadContract(
        "The SQLite read-model sidecar could not be updated.",
        required=("error",),
        optional=(),
    ),
    "reflection_note": PayloadContract(
        "The run-end distillation: the causal note, the lessons and the auto-skills it proposed.",
        required=(
            "at_nodes", "coverage_digest", "fingerprint", "finish_seq", "lessons", "n_lessons",
            "n_skill_candidates", "n_skills", "n_skills_demoted", "n_skills_promoted_earlier",
            "note", "prior_citations", "regime_contrast", "skill_candidates", "skills",
            "skills_demoted", "task_id"
        ),
        optional=(),
    ),
    "repair_critic_verdict": PayloadContract(
        "The critic's judgement on one repair round, over the durable repairs it could see.",
        required=(
            "after", "attempt", "durable_repairs", "generation", "judged", "node_id",
            "rationale", "source", "verdict"
        ),
        optional=(),
    ),
    "report_generated": PayloadContract(
        "A run report was written, at a node and for a stated trigger.",
        required=("at_node", "content", "trigger"),
        optional=("finalize_scope", "generation", "refresh_id"),
    ),
    "report_refresh_failed": PayloadContract(
        "A paid report refresh failed before anything was written — sanitized, retry-safe.",
        required=(),
        optional=("error_kind", "generation", "refresh_id"),
    ),
    "report_review_started": PayloadContract(
        "An optional independent report-review paid claim, bound to exact report/native evidence.",
        required=("generation", "input_digest", "request_digest", "review_id", "source_event_seq"),
        optional=(),
    ),
    "report_review_completed": PayloadContract(
        "An advisory independent-context review with exact native citations; no execution authority.",
        required=("content", "generation", "request_digest", "review_id"),
        optional=(),
    ),
    "report_review_failed": PayloadContract(
        "A sanitized terminal failure of an optional paid review; never a replacement report.",
        required=("error_kind", "generation", "request_digest", "review_id"),
        optional=(),
    ),
    "report_refresh_started": PayloadContract(
        "The durable idempotency claim for one paid report refresh.",
        required=(),
        optional=("generation", "refresh_id"),
    ),
    "research_attempted": PayloadContract(
        "A deep-research pass was PAID for — the receipt its memo closes by `attempt_id`.",
        required=("at_node", "attempt_id", "manual", "trigger"),
        optional=(),
    ),
    "research_completed": PayloadContract(
        "One deep-research memo: its claims with evidence bindings, plan, literature and verifier verdicts.",
        required=("at_node", "memo", "served_manual", "trigger"),
        optional=("attempt_id", "converged_skips", "memo_id"),
    ),
    "restart": PayloadContract(
        "The operator handed a paused run to a replacement owner.",
        required=(),
        optional=(),
    ),
    "resume": PayloadContract(
        "The operator resumed a paused run.",
        required=(),
        # `reason`: the operator's or agent's own words (doc 82 П5); the fold reads none.
        optional=("reason",),
    ),
    "resume_requested": PayloadContract(
        "A durable resume intent, appended before the engine is spawned.",
        required=("mode",),
        optional=("auto_resume", "launch_claim", "request_seq"),
    ),
    "resume_served": PayloadContract(
        "The replacement owner acquired the singleton lock and served the resume.",
        required=(),
        optional=("activity_recovery", "engine_owner_boundary"),
    ),
    "reward_hack_suspected": PayloadContract(
        "The reward-hack scan's signals about one node's code, over a named code digest.",
        required=("code_digest", "evidence_version", "generation", "node_id", "signals"),
        optional=("attempt",),
    ),
    "run_abort": PayloadContract(
        "The run was aborted, with the reason.",
        required=("reason",),
        optional=(),
    ),
    "run_concepts": PayloadContract(
        "The run's BASE concept set, which nodes inherit.",
        required=("concepts",),
        optional=(),
    ),
    "run_finished": PayloadContract(
        "The run ended: the reason, the log position it ended at, and its final spend.",
        required=(),
        optional=(
            "after_seq", "calls", "completion_tokens", "cost", "error",
            "finalization_required", "finalize_scope", "priced_calls", "prompt_tokens",
            "reason", "total_tokens"
        ),
    ),
    "run_loop_exited": PayloadContract(
        "Why the engine's outer loop exited (one of `RUN_EXIT_REASONS`).",
        required=("reason",),
        optional=(),
    ),
    "run_relocated": PayloadContract(
        "An explicit directory move that preserves run_uid and all pinned launch authority.",
        required=("from_run_id", "previous_event_seq", "previous_event_sha256", "reason", "run_uid", "to_run_id"),
        optional=(),
    ),
    "run_reopened": PayloadContract(
        "A finished run was reopened for more work.",
        required=(),
        optional=(),
    ),
    "run_setup_finished": PayloadContract(
        "The task's setup command finished: exit code, environment delta, stderr tail.",
        required=(
            "command", "dropped_requirements", "env_delta", "exit_code", "stderr_tail",
            "timed_out"
        ),
        optional=(),
    ),
    "run_setup_started": PayloadContract(
        "The task's setup command started, in a named working directory.",
        required=("after_interrupted_attempt", "command", "cwd"),
        optional=("reverified_missing",),
    ),
    "run_started": PayloadContract(
        "The run's launch record: task, goal, direction, and the settings pinned at launch (invariant #6).",
        required=(),
        optional=(
            "card_driven_selection", "config_hash", "direction", "dirty_inputs", "env",
            "eval_env", "eval_env_absent_from_task", "eval_parallel", "explicit_settings", "goal",
            "holdout_fraction", "holdout_select", "llm_parallel", "reference_score",
            "require_approval", "run_id",
            "run_uid", "seed_base", "select_verifier", "select_verifier_contract", "select_verifier_samples",
            "speculation_calibration_gpu_inventory", "speculation_calibration_profile_digest",
            "speculation_calibration_seed", "speculation_depth", "speculation_depth_auto",
            "speculation_gate_receipt_digest", "speculation_implementation_digest",
            "speculation_policy_scope", "speculation_runtime_scope_sha256", "split_salt",
            "task_id", "task_identity", "trust_gate", "upstream", "verifier_ci_tie", "workspace"
        ),
    ),
    "run_width_settled": PayloadContract(
        "The run's live width was re-pinned, with the evidence behind the new value.",
        required=(),
        optional=(
            "evidence", "finish_data", "finish_report_planned", "previous", "reason", "scope",
            "step"
        ),
    ),
    "rung_promoted": PayloadContract(
        "The successive-halving rung that promoted a named set of survivors.",
        required=(),
        optional=("finish_data", "finish_report_planned", "rung", "scope", "step", "survivors"),
    ),
    "score_metrics_backfilled": PayloadContract(
        "Secondary metrics read back off the score stage's own artifact after the fact.",
        required=(
            "extra_metrics", "generation", "node_id", "precision_decimals", "read_at",
            "unrecoverable"
        ),
        optional=("attempt",),      # same reason as `applied_params_backfilled` (EVT-09)
    ),
    "set_strategy": PayloadContract(
        "The operator set the search strategy.",
        required=("strategy",),
        optional=(),
    ),
    "setup_finished": PayloadContract(
        "Workspace setup finished, with the manifest it produced.",
        required=("manifest", "seconds"),
        optional=(),
    ),
    "setup_started": PayloadContract(
        "Workspace setup started, for a goal and a repo.",
        required=("goal", "phase", "repo"),
        optional=(),
    ),
    "setup_step": PayloadContract(
        "One workspace-setup step.",
        required=(),
        optional=("sources", "step"),
    ),
    "spec_approval_requested": PayloadContract(
        "The proposed evaluation spec is waiting for a human.",
        required=("eval",),
        optional=(),
    ),
    "spec_approved": PayloadContract(
        "The evaluation spec was ratified; the optimization loop trusts it from here.",
        required=(),
        optional=(),
    ),
    "spec_drift": PayloadContract(
        "One evaluation's spec drifted from the ratified one.",
        required=(),
        optional=("attempt", "generation", "node_id", "seed"),
        stored_whole=True,
    ),
    "spec_proposed": PayloadContract(
        "The onboarding agent's proposed evaluation spec and metric adapter.",
        required=(),
        optional=("eval", "metric"),
        stored_whole=True,
    ),
    "speculation_depth_settled": PayloadContract(
        "The speculation depth this run settled on, and the evidence behind it.",
        required=("reason",),
        optional=(
            "depth", "error", "eval_seconds", "evidence", "generation", "node_id", "previous"
        ),
    ),
    "skills_promoted": PayloadContract(
        "The mid-run per-card skill promotion: which settled cards it judged, and what it wrote.",
        required=("at_node", "cards", "count", "promoted", "skill_candidates", "skills", "trigger"),
        optional=(),
    ),
    "stage_finished": PayloadContract(
        "One stage of a multi-stage eval pipeline finished: name, status, exit code, seconds.",
        required=(),
        optional=("attempt", "exit_code", "generation", "log_spans", "name", "node_id", "seconds", "status"),
    ),
    "stage_rollback": PayloadContract(
        "A failed stage's rollback to a checkpoint — accepted, or refused with a reason.",
        required=(
            "accepted", "attempt", "failed_stage", "generation", "node_id", "refusal", "stage"
        ),
        optional=("start",),
    ),
    "strategy_decision": PayloadContract(
        "The Strategist's consult: the strategy it returned and the context it was given.",
        required=("at_node", "ctx", "strategy"),
        optional=("developer_application", "width_unfilled"),
    ),
    "trace_export_health": PayloadContract(
        "The span exporter is unhealthy — one row per distinct state, never on a healthy run.",
        required=(),
        # THE WHOLE `metrics()` DICT, which is what the writer publishes and what
        # `core/tracing.py::AsyncJsonlSpanExporter.metrics` says it publishes. Eleven keys were
        # declared against twenty-five written; the missing fifteen include the `dropped_*` family
        # (per `_TRACE_EXPORT_DROP_REASONS`), the `stopped_*` family (per
        # `TRACE_WORKER_STOP_REASONS`) and `last_export_error` / `worker_stop_detail`, the two
        # fields tracing.py's own comments name as what a human debugging a stalled exporter needs.
        # `buffered_spans` was declared while NOTHING writes it.
        optional=(
            "accepted_spans", "buffered_bytes", "dropped_queue_bytes", "dropped_queue_full",
            "dropped_serialization_error", "dropped_shutdown", "dropped_shutdown_timeout",
            "dropped_spans", "dropped_worker_start", "export_failures", "exported_spans",
            "last_export_error", "loss_receipt_failures", "loss_receipts", "queued_spans",
            "shutdown", "stopped_abandoned", "stopped_crashed", "stopped_idle",
            "stopped_receipt_failed", "stopped_retired", "stopped_shutdown", "worker_alive",
            "worker_stop_detail", "worker_stop_reason"
        ),
    ),
    "train_monitor_alert": PayloadContract(
        "The live training-log judge's verdict about one running stage, and the log role it judged.",
        required=("confidence", "generation", "log_role", "node_id", "reason", "status"),
        # …AND THE FIVE OVERRUN COLUMNS `train_monitor.py::stamp_projected_overrun` fills and the
        # alert then `.update()`s in. A `.update()` is never an assignment TARGET, so the writer
        # scan could not see them and reported this type fully covered; two of the five
        # (`projected_overrun_s`, `stage_wall_s`) are read live by `serve/attention.py`.
        optional=(
            "checkpoint_id", "citation_resolved", "confidence_valid", "evidence_locator", "evidence_source", "fault",
            "kill", "kill_role_withheld", "kill_superseded_by", "overrun_alert_floor_s",
            "overrun_beyond_noise_s", "projected_overrun_s", "repair_decided", "source",
            "stage", "stage_grace_s", "stage_wall_s", "stop_decided", "trajectory",
            "trajectory_veto"
        ),
    ),
    "trust_gate_changed": PayloadContract(
        "The run's trust gate was changed, by a named source (last write wins).",
        required=("source", "trust_gate"),
        optional=(),
    ),
    "metric_behavior_scan": PayloadContract(
        "A numerical advisory co-metric observation, verified against original native outcomes; no verdict or gate.",
        required=("authority", "checked_metrics", "detector", "evidence_digest", "generation", "limits",
                  "node_id", "parameters", "question", "references", "shifted_metrics",
                  "status", "strongest_shifts", "subject", "version"), optional=(),
    ),
    "trust_scan": PayloadContract(
        "Which trust detectors ran over one node's code, how many findings they made, over what digest.",
        required=(),
        optional=(
            "code_digest", "detectors", "evidence_version", "findings", "generation", "node_id"
        ),
    ),
    "verifier_group_scored": PayloadContract(
        "One verifier round over a GROUP of nodes, keyed on the contract and evidence digests.",
        required=("contract", "members", "requested_samples", "v"),
        optional=("action_id", "request_sha256"),
    ),
    "task_changed": PayloadContract(
        "A re-entry read a task whose identity (defaults left out) differs from the last recorded: "
        "the start's, or a row's `now`.",
        required=("now", "was"),
        optional=(),
    ),
    "workspace_changed": PayloadContract(
        "A re-entry read a workspace source unlike the last recorded reading of its kind, or a way "
        "it was never read before.",
        required=("now", "was"),
        optional=(),
    ),
    "workspace_seeded": PayloadContract(
        "A workspace was seeded: actual node/lifecycle, copied base bytes and materialized inputs.",
        required=("materialized", "node_id"),
        optional=("base_revision", "generation", "workdir", "workspace_bytes"),
    ),
}
