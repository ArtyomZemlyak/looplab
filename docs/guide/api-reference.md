# HTTP API reference

**Generated** from the server's own OpenAPI schema by `python -m looplab.serve.api_reference` and
pinned by `tests/test_api_reference.py` (doc 52 row 25): a route that lands without a regenerated
page is a red test, so the surface cannot grow undocumented. Every row is `(method, path,
deprecated)` plus the handler's docstring first line and its declared response model — edit the
handler, not this page. The live schema is served at `/openapi.json`; the interactive form at
`/docs`. Refusal codes are `serve/http.py::REFUSALS` (`docs/guide/ui.md`), and the control
vocabulary a client may append is `serve/protocol.py::CONTROL_EVENTS`.

<!-- generated: api routes -->

230 routes on 198 paths; 10 deprecated; 27 with a declared response model.

### `/api`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/{kind}` | *List Author* (no docstring) | — |  |
| `PUT` | `/api/{kind}/{name}` | *Write Author* (no docstring) | — |  |

### `/api/agent-events`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/agent-events` | Actionable events LoopLab recorded for external agents, oldest first. | — |  |

### `/api/agent-notify`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/agent-notify` | The operator's notification hook, its delivery watermark and the recent ledger. | — |  |
| `PUT` | `/api/agent-notify` | Configure the hook: `{command: [argv...] \| "string", vars: {...}, debounce_s, ...}`. | — |  |
| `DELETE` | `/api/agent-notify` | Remove the hook, or the named connection `?hook=` (the outbox and ledger stay). | — |  |
| `POST` | `/api/agent-notify/test` | Run the configured command once with a test message; the result lands in the ledger. | — |  |

### `/api/assistant`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/assistant/commands` | *Assistant Commands* (no docstring) | — |  |
| `GET` | `/api/assistant/permissions` | *Assistant Permissions* (no docstring) | — |  |
| `POST` | `/api/assistant/permissions/{req_id}` | *Assistant Resolve* (no docstring) | — |  |
| `GET` | `/api/assistant/progress` | *Assistant Progress* (no docstring) | — |  |
| `POST` | `/api/assistant/revert` | Undo one exact assistant change while its applied post-image is still current. | — |  |
| `GET` | `/api/assistant/sessions` | *Assistant Sessions* (no docstring) | — |  |
| `POST` | `/api/assistant/sessions` | *Assistant Create* (no docstring) | — |  |
| `GET` | `/api/assistant/sessions/{sid}` | *Assistant Get* (no docstring) | — |  |
| `DELETE` | `/api/assistant/sessions/{sid}` | *Assistant Delete* (no docstring) | — |  |
| `POST` | `/api/assistant/sessions/{sid}/cancel` | Stop an in-flight turn. Sets the session's cancel flag; the tool loop checks it at the next | — |  |
| `POST` | `/api/assistant/sessions/{sid}/fork` | *Assistant Fork* (no docstring) | — |  |
| `GET` | `/api/assistant/sessions/{sid}/fork/{action_id}` | *Assistant Fork Status* (no docstring) | — |  |
| `POST` | `/api/assistant/sessions/{sid}/message` | One assistant turn. Persists the user turn, drives the read-only tool loop as a BACKGROUND | — | yes |
| `POST` | `/api/assistant/sessions/{sid}/message_stream` | Streaming variant: SSE of `token` (final-answer tokens), `step`, `todos`, then `done` (the | — |  |
| `POST` | `/api/assistant/sessions/{sid}/share` | Mint a read-only share link. | — |  |
| `DELETE` | `/api/assistant/sessions/{sid}/share` | Revoke every link for this chat. Revocation exists so taking a share back does not mean | — |  |
| `GET` | `/api/assistant/sessions/{sid}/shares` | The owner's view of this chat's live links — never the tokens, only their terms. | — | yes |
| `GET` | `/api/assistant/shared` | Header-carried public capability. | — |  |
| `GET` | `/api/assistant/watches` | *List Watches* (no docstring) | — |  |
| `POST` | `/api/assistant/watches` | Arm standing status/schedule/work from the UI (the agent uses the corresponding watch | — |  |
| `DELETE` | `/api/assistant/watches/{watch_id}` | *Stop Watch* (no docstring) | — |  |
| `PATCH` | `/api/assistant/watches/{watch_id}` | Change an idle scheduled monitor's interval/instruction, preserving permissions and budgets. | — |  |

### `/api/attention`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/attention` | *Attention* (no docstring) | — |  |

### `/api/auth`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/auth/status` | *Auth Status* (no docstring) | — |  |
| `POST` | `/api/auth/verify` | *Auth Verify* (no docstring) | — |  |

### `/api/campaign-runs`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/campaign-runs` | The runs inside the root's CAMPAIGN folders (`<root>/<folder>/<run>`, doc 70 70.1), grouped | — |  |

### `/api/composite-gate`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `POST` | `/api/composite-gate` | Evaluate a versioned multi-cohort gate; the scalar champion is not changed. | — |  |

### `/api/cross-run`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/cross-run/atlas` | Live structured Research Atlas projection, bounded per section. | `CrossRunAtlasResponse` |  |
| `GET` | `/api/cross-run/authored-concepts` | The AUTHORED concept tier (doc 80 §9 item 7): which concepts runs' authors used and on how | — |  |
| `GET` | `/api/cross-run/claim-curation-log` | *Claim Curation Log* (no docstring) | `CurationLogResponse` |  |
| `POST` | `/api/cross-run/claim-decide` | Ratify/reject/pin/clear exactly the claim ID and revision the operator observed. | `ClaimDecisionResponse` |  |
| `POST` | `/api/cross-run/claim-steward` | Run a proposal-only claim review; typed operator actions apply selected proposals. | `StewardProposalResponse` |  |
| `GET` | `/api/cross-run/claims` | Scope/polarity-safe claims with stable IDs and bounded offset pagination. | `CrossRunClaimsResponse` |  |
| `POST` | `/api/cross-run/concept-alias-clear` | Undo the current alias/purge policy without deleting its audit history. | `ConceptAliasResponse` |  |
| `POST` | `/api/cross-run/concept-merge` | Merge one non-empty concept into another; purge is a separate confirmed action. | `ConceptAliasResponse` |  |
| `GET` | `/api/cross-run/concept-policy` | The alias/split registry as a lookup table a browser can APPLY, plus who is in memory. | `CrossRunConceptPolicyResponse` |  |
| `POST` | `/api/cross-run/concept-purge` | Explicitly tombstone one concept after a typed confirmation. | `ConceptAliasResponse` |  |
| `POST` | `/api/cross-run/concept-split` | Record one bounded deterministic split rule set. | `ConceptSplitResponse` |  |
| `POST` | `/api/cross-run/concept-split-clear` | Undo the active split while preserving the append-only history. | `ConceptSplitResponse` |  |
| `POST` | `/api/cross-run/concept-steward` | Run a proposal-only taxonomy review; typed operator actions apply selected proposals. | `StewardProposalResponse` |  |
| `GET` | `/api/cross-run/curation-log` | *Curation Log* (no docstring) | `CurationLogResponse` |  |
| `GET` | `/api/cross-run/task-facets` | Read strict governed task facets and the revision needed to update them. | `TaskFacetsResponse` |  |
| `POST` | `/api/cross-run/task-facets` | Record an agent-authored facet decision using the existing strict ledger. | `TaskFacetsSetResponse` |  |

### `/api/genesis`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `POST` | `/api/genesis` | Pre-run BOSS: turn a one-line goal into an editable run spec (name + task + key settings). | — |  |
| `GET` | `/api/genesis/{job_id}` | Poll a pending genesis plan (the agentic loop runs in the background so a slow model doesn't | — |  |

### `/api/gpu`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/gpu` | *Gpu* (no docstring) | — |  |

### `/api/gpu-queue`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/gpu-queue` | Who holds the host GPU pool, who waits for it (FIFO order) and every run's GPU gate. | — |  |

### `/api/health`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/health` | P1-3 zero-model liveness: the ONE /api/ route that stays open without a UI token, so a | — |  |

### `/api/jobs`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/jobs/{job_id}` | Poll a generic background job (see _run_as_job): `running` until done, then the result dict | — |  |

### `/api/llm`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `POST` | `/api/llm/health` | One revision-fenced, idempotent and output-capped provider reachability mutation. | — |  |

### `/api/memory`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/memory` | *Memory* (no docstring) | — |  |

### `/api/operations`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/{kind}/{name}/operations/{operation_id}` | *Get Author Operation* (no docstring) | `AuthoringOperationResponse` |  |
| `PUT` | `/api/{kind}/{name}/operations/{operation_id}` | *Write Author Operation* (no docstring) | `AuthoringOperationResponse` |  |

### `/api/projects`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/projects` | *List Projects* (no docstring) | — |  |
| `POST` | `/api/projects` | *Create Project* (no docstring) | — |  |
| `DELETE` | `/api/projects/{pid}` | *Delete Project* (no docstring) | — |  |
| `PATCH` | `/api/projects/{pid}` | *Patch Project* (no docstring) | — |  |
| `GET` | `/api/projects/{pid}/metric-profile` | *Get Metric Profile* (no docstring) | — |  |
| `PUT` | `/api/projects/{pid}/metric-profile` | *Put Metric Profile* (no docstring) | — |  |

### `/api/research`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `POST` | `/api/research` | DEPRECATED. Best-effort LLM brief for a research topic, to prime a run. Optionally saved | — | yes |

### `/api/review`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/review` | Resolve the credential carried by the tokenless review SPA. | — |  |
| `GET` | `/api/review/comments` | Current, redacted comments only; review capabilities never expose prior revisions. | — |  |
| `GET` | `/api/review/config` | *Review Config* (no docstring) | — |  |
| `GET` | `/api/review/cost` | *Review Cost* (no docstring) | — |  |
| `GET` | `/api/review/nodes/{nid}` | Opt-in evidence projection: source/results, redacted, never live trace sidecars. | — |  |
| `GET` | `/api/review/nodes/{nid}/metrics` | *Review Node Metrics* (no docstring) | — |  |
| `GET` | `/api/review/state` | Return the review-safe state with the same bounded Cards fragment as owner/SSE state. | — |  |

### `/api/run-mirror`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/run-mirror` | Is the run root in memory (tmpfs), is a durable mirror configured | — |  |

### `/api/runs`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/runs` | *List Runs* (no docstring) | — |  |
| `DELETE` | `/api/runs/{run_id}` | Never let a bodyless request delete an uninspected replacement generation. | — | yes |
| `PATCH` | `/api/runs/{run_id}` | Set/clear a run's UI display label. Non-destructive: the run dir id is unchanged. | — |  |
| `GET` | `/api/runs/{run_id}/agent-event-ack` | List optional handoff acknowledgements for a run generation. | — |  |
| `POST` | `/api/runs/{run_id}/agent-event-ack` | Record an optional recipient handoff acknowledgement; no work is authorized. | — |  |
| `POST` | `/api/runs/{run_id}/agent-handoff` | Send an optional addressed wake-up; this does not authorize or launch work. | — |  |
| `GET` | `/api/runs/{run_id}/agent-notify` | This run's recent actionable events, its delivery ledger rows and hook variables. | — |  |
| `PUT` | `/api/runs/{run_id}/agent-notify` | Set this run's hook variables (e.g. `{"thread": "<id>"}`) or switch its notifications | — |  |
| `GET` | `/api/runs/{run_id}/agents_md` | DEPRECATED. Serve a run's AGENTS.md. | — | yes |
| `GET` | `/api/runs/{run_id}/artifact` | Serve ONE artifact's content for inline viewing. `root` must be one of the ids returned by | — |  |
| `GET` | `/api/runs/{run_id}/artifact/meta` | Describe ONE artifact without interpreting it as code: size, sha256 (skipped over 512 MiB), | — |  |
| `GET` | `/api/runs/{run_id}/artifact/raw` | Serve ONE raster image (PNG/JPEG/GIF/WebP) or PDF for inline preview. The suffix AND the | — |  |
| `GET` | `/api/runs/{run_id}/artifacts` | List files currently visible to the run, grouped by root. | — |  |
| `GET` | `/api/runs/{run_id}/attempt-logs` | Logs of earlier lifecycles, kept when a node's workdir was rebuilt (reset/retry). | — |  |
| `GET` | `/api/runs/{run_id}/attempt-status` | Read a compact native, wrapped or imported attempt status. | — |  |
| `GET` | `/api/runs/{run_id}/cards/{card_id}/trace` | One CARD's whole story: the research that proposed it, then every node it produced. | — |  |
| `POST` | `/api/runs/{run_id}/chat` | Advisory chat grounded on a run (and optionally one experiment node). Read-only — it | — | yes |
| `GET` | `/api/runs/{run_id}/chat-log` | The saved chat turns for this run, in order ({role:'user'\|'assistant'\|'action', …}). | — |  |
| `POST` | `/api/runs/{run_id}/chat-log` | Append ONE chat turn (the verbatim feed entry: role/content/trace or role/action/status) | — |  |
| `GET` | `/api/runs/{run_id}/code` | The run's code: bases (with upstream evidence), per-attempt commits with changed paths, | — |  |
| `GET` | `/api/runs/{run_id}/code/diff` | A bounded unified diff of one commit of the run's code repository against `against` | — |  |
| `POST` | `/api/runs/{run_id}/code/overlay` | Preview the `files`/`deleted` overlay a worktree, a patch or a foreign git branch | — |  |
| `POST` | `/api/runs/{run_id}/code/sync` | Build the attempt commits the log implies but no code_snapshot recorded (old runs). | — |  |
| `GET` | `/api/runs/{run_id}/code/worktrees` | The run's agent worktrees: path (in or outside the run directory), branch, start, HEAD | — |  |
| `POST` | `/api/runs/{run_id}/code/worktrees` | Check out the run's active base (or `node:<id>`) from the PRIVATE run repository into | — |  |
| `POST` | `/api/runs/{run_id}/command` | Action-router (Workstream C): turn a free-text instruction into EITHER a concrete control | — |  |
| `GET` | `/api/runs/{run_id}/command-receipt` | Observe a saved command by ID or Idempotency-Key without restarting work. | — |  |
| `POST` | `/api/runs/{run_id}/commands` | *Submit Command* (no docstring) | `RunCommandRecord` |  |
| `GET` | `/api/runs/{run_id}/commands/{command_id}` | Recover and observe a command; nonterminal records can restart workers. | `RunCommandRecord` |  |
| `POST` | `/api/runs/{run_id}/commands/{command_id}/retry` | *Retry Command* (no docstring) | `RunCommandRecord` |  |
| `GET` | `/api/runs/{run_id}/comments` | *List Comments* (no docstring) | — |  |
| `GET` | `/api/runs/{run_id}/comments/{comment_id}/history` | *Comment History* (no docstring) | — |  |
| `GET` | `/api/runs/{run_id}/concepts` | Return one versioned, bounded, generation-bound ConceptFrame. | — |  |
| `POST` | `/api/runs/{run_id}/concepts/lens` | Create one generation-bound derived lens behind a durable paid-work claim. | — |  |
| `POST` | `/api/runs/{run_id}/concepts/lens/abandon` | Explicitly terminalize an orphaned/uncertain paid claim without provider retry. | — |  |
| `GET` | `/api/runs/{run_id}/concepts/lens/recovery` | Discover current-generation paid work after the browser loses its private receipt. | — |  |
| `POST` | `/api/runs/{run_id}/concepts/lens/recovery/abandon` | Resolve one exactly identified orphan without possessing or replaying its paid key. | — |  |
| `GET` | `/api/runs/{run_id}/config` | *Run Config* (no docstring) | `RunConfigResponse` |  |
| `PUT` | `/api/runs/{run_id}/config` | Per-run settings edit: rewrite THIS run's config.snapshot.json so a later RESUME re-enters | `RunConfigUpdateResponse` |  |
| `GET` | `/api/runs/{run_id}/cost` | *Run Cost* (no docstring) | — | yes |
| `POST` | `/api/runs/{run_id}/deletions` | Delete one exact run generation through an operation-bound durable transaction. | — |  |
| `GET` | `/api/runs/{run_id}/deletions/{operation_id}` | *Observe Run Deletion* (no docstring) | — |  |
| `GET` | `/api/runs/{run_id}/events` | Stream canonical public state frames — a full `state` frame first, then `state_delta` | — |  |
| `GET` | `/api/runs/{run_id}/experiments/{experiment_id}/comparison` | The experiment's declared contrasts, computed now by LoopLab with provenance. | — |  |
| `GET` | `/api/runs/{run_id}/external-telemetry` | Sanitized revision/usage receipts, separate ledgers and explicit unknown coverage. | — |  |
| `GET` | `/api/runs/{run_id}/gpu-gate` | This run's GPU gate and what it still waits for (empty `blockers` = open). | — |  |
| `PUT` | `/api/runs/{run_id}/gpu-gate` | Hold this run's GPU admission, or start it only after other runs' engines exit. | — |  |
| `GET` | `/api/runs/{run_id}/harness-checkpoints` | Pending mandatory stage checks and live training/rank observations. | — |  |
| `POST` | `/api/runs/{run_id}/harness-checkpoints` | Answer exactly one checkpoint; the engine applies the verdict before advancing. | — |  |
| `GET` | `/api/runs/{run_id}/harness-contract` | Effective choices and enforced task constraints for this run incarnation. | — |  |
| `POST` | `/api/runs/{run_id}/harness-decisions` | Record a reviewed choice for an enabled phase, bound to the submitted idea. | — |  |
| `GET` | `/api/runs/{run_id}/harness-handoff` | Credential-free connection context for an already launched external run. | — |  |
| `GET` | `/api/runs/{run_id}/harness-hypotheses` | Live pure-belief board and whether configured duplicate review is due. | — |  |
| `POST` | `/api/runs/{run_id}/harness-hypotheses` | Record a duplicate review; a merge and its receipt append atomically. | — |  |
| `GET` | `/api/runs/{run_id}/harness-identity` | Bounded identity discovery; reads no broad state projection and starts no work. | — |  |
| `GET` | `/api/runs/{run_id}/harness-monitor-rules` | The run's declared routine-answer rules for checkpoints (null when none). | — |  |
| `PUT` | `/api/runs/{run_id}/harness-monitor-rules` | Declare which checkpoint questions are ROUTINE, so LoopLab answers them itself. | — |  |
| `GET` | `/api/runs/{run_id}/harness-policy` | What the operator lets the agent amend in this run, and its node-addition cap. | — |  |
| `PUT` | `/api/runs/{run_id}/harness-policy` | Set the agent's amendment level and node cap (the agent token is refused here). | — |  |
| `GET` | `/api/runs/{run_id}/harness-progress` | Live external obligations, pending questions and paged decision histories. | — |  |
| `POST` | `/api/runs/{run_id}/harness-reviews` | Record a configured end-of-run review, including a reason for no action. | — |  |
| `GET` | `/api/runs/{run_id}/harness-selection` | Current selector ties and MCTS branches requiring an agent judgment. | — |  |
| `POST` | `/api/runs/{run_id}/harness-selection/values` | Estimate remaining headroom for the complete live MCTS candidate batch. | — |  |
| `POST` | `/api/runs/{run_id}/harness-selection/verify` | Score one complete live selector tie against its evidence digests. | — |  |
| `POST` | `/api/runs/{run_id}/lessons` | Record an external agent's evidence-linked cross-run lesson idempotently. | — |  |
| `GET` | `/api/runs/{run_id}/lifecycle` | Bounded identity/liveness probe used after a terminal SSE stream closes. | — |  |
| `GET` | `/api/runs/{run_id}/log` | Raw event envelopes (for the activity feed + event/span explorer). `since` = exclusive | — | yes |
| `GET` | `/api/runs/{run_id}/log-page` | Bounded timeline transport. Cursors survive append and fail closed across run reset. | — |  |
| `GET` | `/api/runs/{run_id}/memory-attribution` | What a cascading delete WOULD remove from cross-run memory, and what it would keep. | — |  |
| `POST` | `/api/runs/{run_id}/memory-purge` | Finish a cascade whose store was locked at the moment the run was deleted. | — |  |
| `GET` | `/api/runs/{run_id}/nodes/{nid}` | *Node Detail* (no docstring) | — |  |
| `POST` | `/api/runs/{run_id}/nodes/{nid}/clear_trace` | Erase ONE node's spans from spans.jsonl — the "clear this node's trace" button. spans.jsonl | — |  |
| `GET` | `/api/runs/{run_id}/nodes/{nid}/conversation` | The node's trace as a LINEAR, de-duplicated conversation: the system+user request shown | — |  |
| `GET` | `/api/runs/{run_id}/nodes/{nid}/episodes` | THE MAP of one node's trace: every episode (band) it recorded, with none of their contents. | — |  |
| `GET` | `/api/runs/{run_id}/nodes/{nid}/logs` | Live training/eval logs for a node — the streamed stdout/stderr of its eval + setup | — |  |
| `GET` | `/api/runs/{run_id}/nodes/{nid}/metrics` | Online metric SERIES a node's training logged — every scalar (loss, each recall@k, grad | — |  |
| `GET` | `/api/runs/{run_id}/nodes/{nid}/runtime-params` | The configuration documents one attempt carried, as a flat parameter table (doc 77 §2). | — |  |
| `GET` | `/api/runs/{run_id}/nodes/{nid}/seed-files` | Verified pre-overlay base inventory/text, explicitly read for one current measured attempt. | — |  |
| `GET` | `/api/runs/{run_id}/nodes/{nid}/trace` | The LIGHT trace tree for ONE node — the hot path for expanding a node's trace card. Reads | — |  |
| `GET` | `/api/runs/{run_id}/nodes/{node_id}/failure-forensics` | Every recorded forensic record of a node's failed attempts (newest first) — the | — |  |
| `GET` | `/api/runs/{run_id}/notify-scope` | Whether the run is excluded from each existing hook's run filter. | — |  |
| `POST` | `/api/runs/{run_id}/notify-scope/attach` | Attach exactly this run to one existing hook, preserving all other configuration. | — |  |
| `POST` | `/api/runs/{run_id}/novelty-preview` | Compare an idea with tried nodes using LoopLab's pure graded novelty rubric. | — |  |
| `POST` | `/api/runs/{run_id}/operator-notes` | Record durable operator guidance, never agent-authored operator authority. | — |  |
| `GET` | `/api/runs/{run_id}/pending-inject` | Read an original command's exact queue identity; this grants no cancellation authority. | — |  |
| `POST` | `/api/runs/{run_id}/pending-inject-cancellation` | Cancel only an exact unmaterialized inject head with stopped ownership; never spawn. | — |  |
| `GET` | `/api/runs/{run_id}/per-query` | The run's current per-query uploads (latest per node and test) and their test ids. | — |  |
| `POST` | `/api/runs/{run_id}/per-query` | Upload a terminal node's per-query arrays; LoopLab derives the shared test id. | — |  |
| `POST` | `/api/runs/{run_id}/per-query/preflight` | Check metadata before reading arrays. The upload rechecks under its write fences. | — |  |
| `GET` | `/api/runs/{run_id}/profile-measurements` | Read declared profile keys from current node measurements without recomputation. | — |  |
| `POST` | `/api/runs/{run_id}/project` | *Assign Run* (no docstring) | — |  |
| `GET` | `/api/runs/{run_id}/protocol` | The run's pre-registered experiments, its amendment audit trail and the agent policy. | — |  |
| `POST` | `/api/runs/{run_id}/protocol/amendments` | Append an experiment, or record a task/file/budget amendment with its reason and diff. | — |  |
| `GET` | `/api/runs/{run_id}/prov` | W3C-PROV-style provenance of the search DAG AND of what the run claimed: each node's | — |  |
| `GET` | `/api/runs/{run_id}/readiness-bindings` | Read late-binding receipts and current scope/attempt status, without granting authority. | — |  |
| `POST` | `/api/runs/{run_id}/readiness-bindings` | Bind a terminal producer manifest to unchanged scientific scope; grants no execution. | — |  |
| `POST` | `/api/runs/{run_id}/report-figures` | Copy ONE raster image artifact into the run's report-figure store and return its id | — |  |
| `GET` | `/api/runs/{run_id}/report-figures/{figure_id}` | Serve one stored report figure (re-verified against its own sha256). | — |  |
| `GET` | `/api/runs/{run_id}/report-review` | *Get Report Review* (no docstring) | — |  |
| `POST` | `/api/runs/{run_id}/report-review` | *Post Report Review* (no docstring) | — |  |
| `GET` | `/api/runs/{run_id}/report/versions` | Every `report_generated` row, newest first: seq, when, who published it, its content | — |  |
| `GET` | `/api/runs/{run_id}/report/versions/{seq}` | The sanitized content of the report published at `seq` (the fold's own sanitizer). | — |  |
| `GET` | `/api/runs/{run_id}/report/versions/{seq}/metric-bindings` | Resolve report references to matching native per-query upload metadata. | — |  |
| `POST` | `/api/runs/{run_id}/report_refresh` | Force a high-quality regeneration of the agent-authored run report NOW. Appends a | — |  |
| `GET` | `/api/runs/{run_id}/research-briefing` | Current bounded research and action context; observations do not grant authority. | — |  |
| `GET` | `/api/runs/{run_id}/research-export` | Export a bounded campaign overview and selected sanitized report versions. | — |  |
| `GET` | `/api/runs/{run_id}/research-map` | Bounded read-only map of registered experiments, node references and reports. | — |  |
| `POST` | `/api/runs/{run_id}/research-memo-review` | Advisory feedback on a draft research memo; this read does not publish or gate work. | — |  |
| `GET` | `/api/runs/{run_id}/research-notices` | Read bounded saved command notices; missing historical notices remain unknown. | — |  |
| `POST` | `/api/runs/{run_id}/research-notices` | Record an optional self-attested notice disposition, without creating a gate. | — |  |
| `GET` | `/api/runs/{run_id}/research-workflow` | Canonical external research process; this read grants no execution authority. | — |  |
| `POST` | `/api/runs/{run_id}/reset` | round-7 "Replay": reset a run IN PLACE — archive its event log + spans + node workspaces and | — |  |
| `POST` | `/api/runs/{run_id}/resolve-activity-claims` | Guarded operator recovery for an ownership claim that cannot be proven dead. | — |  |
| `GET` | `/api/runs/{run_id}/result-notices` | Brief node/run completion evidence for Assistant chat. Pure read, no model call. | — |  |
| `POST` | `/api/runs/{run_id}/result-notices` | Attach a short external interpretation to an exact measured completion. | — |  |
| `GET` | `/api/runs/{run_id}/reviews` | *List Reviews* (no docstring) | — |  |
| `POST` | `/api/runs/{run_id}/reviews` | *Create Review* (no docstring) | — |  |
| `DELETE` | `/api/runs/{run_id}/reviews/{link_id}` | *Revoke Review* (no docstring) | — |  |
| `POST` | `/api/runs/{run_id}/skill-candidates` | Draft an auto-skill from a fresh supported lesson; promotion is server-derived. | — |  |
| `GET` | `/api/runs/{run_id}/spans/{sid}` | Bounded, redacted I/O projection for one observation; raw diagnostics stay in spans.jsonl. | — |  |
| `GET` | `/api/runs/{run_id}/state` | Return the bounded public run state. | `PublicRunStateResponse` |  |
| `POST` | `/api/runs/{run_id}/suggest` | Turn the chat discussion (or a free-form instruction) into a CONCRETE experiment idea | — | yes |
| `POST` | `/api/runs/{run_id}/supertask` | *Assign Supertask* (no docstring) | — |  |
| `GET` | `/api/runs/{run_id}/trace` | *Trace* (no docstring) | — |  |
| `GET` | `/api/runs/{run_id}/trace/by_trace/{trace_id}` | Spans of ONE operation's trace (by trace_id) as a tree, WITH capped I/O — powers the | — |  |
| `GET` | `/api/runs/{run_id}/trace/by_trace/{trace_id}/conversation` | ONE operation's trace as the LINEAR conversation, the twin of `/nodes/{nid}/conversation`. | — |  |
| `GET` | `/api/runs/{run_id}/trace/tail` | LIVE 'what is the agent doing right now' feed: the most recent generation (LLM thinking/ | — |  |
| `GET` | `/api/runs/{run_id}/upstream` | Read current base, independently paged nominations/history, optionally for one source. Starts no work. | — |  |
| `POST` | `/api/runs/{run_id}/upstream/advance` | Explicit current-evidence CAS, only with a stopped engine; then resume separately. | — |  |
| `POST` | `/api/runs/{run_id}/upstream/check` | Buy explicit real source repetitions, old-recipe artifact regressions and trigger tests. | — |  |
| `POST` | `/api/runs/{run_id}/upstream/proposals` | Author a generalized capability in a run-owned Maintainer git worktree; no base switch. | — |  |
| `POST` | `/api/runs/{run_id}/upstream/recover` | Operator abandonment of an interrupted claim, granting no pass and no resume. | — |  |
| `GET` | `/api/runs/{run_id}/upstream/requests/{proposal_id}` | Read one fenced base64 page of the original proposal. Diagnostic only; starts no work. | — |  |
| `GET` | `/api/runs/{run_id}/work-claims` | Read authored work declarations of selected same-task peers; no exclusivity or launch gate. | — |  |

### `/api/scope-report`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/scope-report/{scope_type}/{scope_id}` | *Get Scope Report* (no docstring) | — |  |
| `POST` | `/api/scope-report/{scope_type}/{scope_id}/generate` | Generate (or regenerate) the cross-run report for a scope. On-demand only — the agent reads | — |  |

### `/api/scope-report-actions`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/scope-report-actions/{action_id}` | *Get Scope Report Action* (no docstring) | — |  |
| `POST` | `/api/scope-report-actions/{action_id}/abandon` | Explicitly release an indeterminate paid-action fence without erasing its identity. | — |  |

### `/api/settings`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/settings` | *Get Settings* (no docstring) | `SettingsSnapshotResponse` |  |
| `PUT` | `/api/settings` | *Put Settings* (no docstring) | `SettingsUpdateResponse` |  |
| `GET` | `/api/settings/schema/{version}` | Revalidated display metadata for the versioned Settings/Config form contract. | `SettingsUISchemaResponse` |  |
| `PUT` | `/api/settings/secret` | Store (or clear) a secret credential securely. The value is written owner-only to | `SecretUpdateResponse` |  |

### `/api/shared-tests`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/shared-tests/{test_id}` | Every node, in every run under this root, scored on one shared test id. | — |  |

### `/api/start`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `POST` | `/api/start` | *Start Run* (no docstring) | — |  |
| `POST` | `/api/start/preflight` | Validate and resolve a launch without writing, reserving a name, or starting an engine. | — |  |
| `POST` | `/api/start/{run_id}/resolve-claim` | Operator recovery for a crash-window claim whose child identity cannot be proven. | — |  |
| `GET` | `/api/start/{run_id}/status` | Observe one exact durable startup. GET never launches or resumes an engine. | — |  |

### `/api/supertasks`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/supertasks` | *List Supertasks* (no docstring) | — |  |
| `POST` | `/api/supertasks` | *Create Supertask* (no docstring) | — |  |
| `DELETE` | `/api/supertasks/{sid}` | *Delete Supertask* (no docstring) | — |  |
| `PATCH` | `/api/supertasks/{sid}` | *Patch Supertask* (no docstring) | — |  |
| `GET` | `/api/supertasks/{sid}/campaign` | The super-task's campaign report: computed comparisons + the authored narrative. | — |  |
| `POST` | `/api/supertasks/{sid}/campaign/narrative` | Publish a new revision of the campaign narrative (compare-and-swap on the revision). | — |  |

### `/api/tasks`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `GET` | `/api/tasks` | Discover runnable task JSON files (the `examples/` catalogue by default, plus any in the | — | yes |

### `/api/validate`

| method | path | summary | response model | deprecated |
|---|---|---|---|---|
| `POST` | `/api/validate` | Is this launch proposal launchable, and if not, why — the same `preflight_start` funnel | — |  |

<!-- /generated -->
