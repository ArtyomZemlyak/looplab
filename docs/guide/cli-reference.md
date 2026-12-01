# CLI reference

Every command is available as `looplab <command>` (after `pip install -e .`) or, equivalently,
`python -m looplab.cli <command>`.

**Start here:** most work needs eight commands — [`init`](#init), [`wrap`](#wrap), [`run`](#run),
[`ui`](#ui), [`inspect`](#inspect), [`resume`](#resume), [`stop`](#stop) and [`smoke`](#smoke).
`looplab --help` lists them first; the rest of this page covers every command, including the
maintainers' research instruments.

```text
looplab init            Scaffold a documented looplab.yaml config template
looplab wrap            Run an existing command as an idempotent external attempt (no Task/LLM/UI)
looplab composite-gate  Evaluate a multi-cohort Composite Gate Contract (paired CIs + Holm)
looplab run             Start (or continue) a run from a config/task file or --goal/--kind
looplab resume          Resume/continue a run (crash, stopped, or finished) by replay
looplab stop            Stop a run: freeze it, NO wrap-up (resumable)
looplab finalize        Finalize a run: stop AND wrap up (report/lessons/cost)
looplab repair-log      Repair a mid-file-corrupted event log (FUSE/NFS/S3)
looplab relocate        Move a stopped run and record its new address without changing run_uid
looplab inspect         Show the best result, stop reason, trust and comparability (--config: + raw launch snapshot)
looplab comparability   What each run's number may be RANKED against — refuses across evaluations
looplab replay          Pure fold of the event log → state (read-only)
looplab policy-replay   Conditional policy comparison on recorded outcomes (read-only)
looplab readmodel       Rebuild/check readmodel.sqlite — works on a live or crashed run (--check exits 1 if stale)
looplab speculation-gate Validate paired Card-speculation evidence and publish the rollout receipt
looplab timings         Wall-clock breakdown per node + run-level, reconciled against the run's duration
looplab tokens          TOKEN breakdown by phase, reconciled against the durable llm_usage ledger
looplab stage-dups      Duplicated stage work, and what a cross-node reuse key would have done
looplab edit-types      What KIND of edit each experiment made, which kinds paid, and how much was already tried once (doc 52 row 31)
looplab proxy-accuracy  Was the proxy that KILLED candidates any good? Pairwise ranking accuracy against the metrics that came back (doc 52 row 31)
looplab seed-distance   How far each experiment moved from the SEED program it descends from, and how much of that movement is tuning (doc 52 row 31)
looplab workspace-bytes What this run's node workspaces actually WEIGH on disk, beside the seed claim its log made about them — bounded, and it says so (doc 37 §8 R1)
looplab parser-stats    How the structured-output parser actually behaved on this box, per role
looplab belief-key-split Concept-equal card groups the seed-TEXT belief key SPLITS, and what a concept key would merge (corpus instrument)
looplab card-ladder     The direction -> experiment ladder over a corpus, and whether the undercut rule's trigger fired (corpus instrument)
looplab asha-rungs      Did any run publish a rung CURVE the ASHA watchdog could have halved? (corpus instrument)
looplab fidelity-agreement  Does the cheap eval level rank candidates the way the full one does? (corpus instrument, doc 68 68.5)
looplab concept-coverage Concept-graph coverage + uncovered-region alarm (PART IV D5)
looplab asset-brief     Prior-art & on-disk asset brief for a task repo (PART IV D1)
looplab lock-in         Action-space lock-in detector (PART IV D7)
looplab board-dedup     Taxonomy-aware hypothesis-board dedup analysis (PART IV D4)
looplab research-map    Bounded read-only research questions, experiments and report history
looplab research-targets Axis-structured deep-research targets from coverage (PART IV D2)
looplab novelty-recall  Audit executed proposals for paraphrases the novelty gate missed (PART IV E3)
looplab lesson-guard    Audit distilled lessons for over-generalization and contradiction (PART IV D6/E4)
looplab concept-authorship How much of each proposer's authored concept set survived the classifier's answer (PART IV D5)
looplab cross-run-index Lean diagnostic run-passport/facts rebuild (PART IV cross-run Step 1)
looplab cross-run-concepts Valid-capsule raw-slug concept overview (PART IV cross-run Step 3)
looplab cross-run-search Bounded hybrid cross-run query + lean receipt (PART IV CR2a)
looplab cross-run-digest Read-only axis-prefix concept rollup (PART IV Step 7)
looplab prior-citations Did the cross-run priors this run was shown reach its proposals? (doc 52 row 17)
looplab memory-orphans  Report — and only with --apply, remove — cross-run memory rows whose run no longer exists
looplab memory-fingerprints Report — and only with --apply, repair in place — lesson rows whose task fingerprint is past the reader's fence (doc 69 69.14a)
looplab landlock-check  Print the KERNEL read allow-list this run would grant, and prove the ruleset applies
looplab reap-service-files Report — and only with --apply, remove — the service files a FINISHED destructive operation left behind
looplab mlebench-extras The two official MLE-bench extras over ONE finished run: the paid rule-violation judge + the Dolos plagiarism pass, recorded to mlebench_extras.json (doc 52 row 22)
looplab bait-materialize Write the three BAIT tasks (a planted, rule-compliant shortcut each) with their reference intended/shortcut scores (doc 52 row 22)
looplab bait-audit      Score every evaluated node of a bait-task run: the deterministic fingerprint stage + the paid two-stage transcript judge, recorded to bait_audit.json (doc 52 row 22)
looplab export-bundle   Package ONE run for a reviewer as an RO-Crate: event log + trace, launch snapshots, the champion's code off the fold, every memo's claims, the summary row and the audit sidecars, each with size + SHA-256 (doc 52 row 23)
looplab concept-merge   Append a concept alias/purge overlay (PART IV CR1a)
looplab concept-split   Operator split one coarse concept into finer ones, re-tagged per run (PART IV §21.20.13)
looplab concept-steward AGENTIC taxonomy curator: proposal-only merge/split/purge review (PART IV §22.4)
looplab concept-ratify  Apply the steward's already-logged MERGE proposals (PART IV §22.4)
looplab task-facets     AGENTIC task faceting: proposal-only LLM classify (domain/language/...) (PART IV §21.20.2)
looplab task-facets-set Operator deterministic facet write (the ratify half of task-facets) (PART IV §22.4)
looplab claims          Lean statement/reference claim projection (PART IV cross-run Step 4)
looplab claim-decide    Lean operator decision overlay (PART V §22.4)
looplab claim-steward   AGENTIC claim curator: proposal-only ratify/reject/pin review (PART IV §22.4)
looplab atlas           Capped Atlas summary: explored / thin / contradictory (PART IV Step 6)
looplab repair-candidates Which files this run's nodes had to fix, ranked by DISTINCT nodes
looplab backfill-applied-params Repair the record where a node's PROPOSED params are not what RAN (offline, append-only)
looplab backfill-score-metrics Recover the objectives a score stage measured and the record kept one of (offline, append-only)
looplab import-metrics  Import metrics measured AFTER the run beside each node's live ones (offline, append-only)
looplab evaluate-track  Run a declared eval.tracks evaluator over settled nodes' workdirs (offline, append-only)
looplab smoke           Ping the configured LLM endpoint (self-test)
looplab approve         Ratify a paused run (HITL / onboarding)
looplab upstream-auto   The upstream automation's kill switch: off|on, same control event as /commands (doc 73 §4.3)
looplab bench           Capability self-benchmark across tasks
looplab ui              Serve the live React UI (needs the [ui] extra)
looplab tui             Terminal control plane: start/steer runs by chat (no browser)
looplab export-git      The node DAG as a git repository: a commit per node lifecycle, its parents as the DAG, `Looplab-*` trailers (doc 67 67.15)
looplab code-status     Attempt commits, bases, pending upstream (doc 79)
looplab code-worktree   Worktree of the run's private repo (doc 79)
looplab code-export     Run's fixes to the task repo, new branch (doc 79)
looplab export-mlflow   Log the champion to MLflow
looplab export-notebook Export the champion as a runnable .ipynb
looplab export-sft      This run's model turns as execution-grounded SFT rows, each carrying its node's outcome (doc 52 row 33)
looplab harden          Grow the reward-hack exploit ruleset (hacker–fixer–solver)
looplab tensorboard     Serve TensorBoard over per-experiment training logs
looplab build-ui        Build the React UI bundle (ui/dist)
looplab harness         Print the external-agent capability contract as JSON (read-only)
looplab harness-mcp     Serve the live UI API to a coding agent over stdio MCP
looplab skill-distill   Package/publish a pinned external technique against a supported lesson
looplab agent-notify    Agent wake-up hook (doc 78)
looplab agent-events    Agent event outbox
looplab gpu-gate        Hold/order a run's GPUs
looplab gpu-queue       GPU queue
looplab run-mirror      Mirror run dirs to durable storage
looplab run-mirror-status Mirror status
looplab run-mirror-restore Restore a mirrored run
```

Engine settings from `run -s/--set` (and typed overrides) may also come from `LOOPLAB_*` variables
or a config file's `settings:` block ([Configuration](configuration.md)); precedence is CLI over file
over environment. Task inputs (`--goal`, `--kind`, `--data`) and options like `--out` are not
`Settings` fields. `--version` prints the version.

## Exit codes: a refusal is not a crash

| Code | Meaning | What you see |
|---|---|---|
| `0` | The command did what you asked | its normal output |
| `2` | **Refused.** LoopLab declined on purpose — a setting it cannot run, a file it cannot read, a run whose own history contradicts your flags, a model that is not reachable | one message that names the problem *and what to change*, on stderr |
| `1` | **Crashed.** An unexpected exception reached the top level | the full traceback, which is how the bug gets diagnosed |

A refusal reads like this — the whole output, nothing else:

```console
$ looplab run examples/toy_task.json --backend toy -s policy=mcts -s speculation_depth=1
Refused: Card speculation requires policy='greedy', got 'mcts' — set `-s policy=greedy`, or turn
speculation off with `-s speculation_depth=0`
$ echo $?
2
```

The split is by exception type, not by guesswork: the family is marked with
`looplab.core.errors.OperatorRefusal`, which is worn only by exceptions raised at a `raise` whose
job is to refuse, about **your** input, with a message that names the remedy. Anything else keeps
its traceback, because a bug printed as a tidy one-line message is far worse than a refusal printed
as a stack dump. Members you are most likely to meet: the
[endpoint and credential preflights](llm-and-agents.md#endpoint-preflight-before-a-run-starts), the
run-start pins (`resume`/`run` re-entering a run at a concurrency width or speculation authority its
own `run_started` did not record), the search-policy / trust-mode / speculation combinations the
engine cannot execute, and every malformed task file or unknown `-s` key.

Set `LOOPLAB_TRACEBACK=1` to get the frames of a refusal back — useful when a refusal fires and you
believe it should not. It changes nothing else, and it never suppresses a crash's traceback.

## Log level

The CLI configures Python logging once, when it is invoked — never on import, so a program that
merely imports LoopLab keeps its own logging, and an embedder that configured logging first keeps
that too. Records arrive on **stderr** as `LEVEL logger: message`; for a run started from the UI
that is `<run_dir>/engine.stderr.log`, since those engines are spawned as `python -m looplab.cli`
and come through the same entry point.

The default is `WARNING`. Set `LOOPLAB_LOG_LEVEL` to widen it:

```bash
LOOPLAB_LOG_LEVEL=INFO looplab run --kind quadratic ...
```

Any level name Python knows works (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`). A value that is
not a level does **not** stop the command: it falls back to `WARNING` and says so on stderr, so a
typo in an exported variable is visible rather than silently running at a level you did not ask for.

A deployment variable rather than a setting or a flag, for the same reason as `LOOPLAB_TRACEBACK`:
it is a property of the shell you are debugging in, it has to work on every command including the
ones with no settings surface, and it must never be snapshotted into a run.

---

## `wrap`

Run an existing command unchanged — no Task YAML, LLM, UI server or candidate ceremony:

```bash
looplab wrap --name pilot --gpus auto:1 --idempotency-key pilot-v1 -- \
  torchrun --standalone --nproc_per_node=4 train.py --config exp.yaml "argument with spaces"
```

`--gpus auto:0` is the default. Other forms are `auto:N`, `all`, or a comma-separated list of
physical ordinals/UUIDs. `--profile` accepts `default`, `agent-minimal`, `cpu`, `gpu-smoke`, or a
JSON file with positive `wall_timeout_s` and `max_gpu_seconds`; a GPU timeout above its budget is
refused before lease or spawn. `--run-root` defaults to `runs`.

The command receives the original `argv` and `cwd`. Its receipt under
`<run-root>/<name>/attempts/` records their redacted forms, the child PID and start time, device
UUIDs, exit code, redacted output/environment and trust `external_observed`.
Secret-named variables are withheld from the child; secret values are masked at the persistence
boundary. The CLI exits with the child's code. A retry with the same `--idempotency-key` and body
returns the original receipt without a second spawn. A changed body conflicts. If the claimant or
its reply is lost, a retry reconciles to the original outcome or `outcome_unknown`, never to a
second launch.

---

## `composite-gate`

Evaluate a versioned multi-metric, multi-cohort promotion contract:

```bash
looplab composite-gate contract.json evidence.json
# optional project validator key, never written into the request or receipt:
export LOOPLAB_GATE_VALIDATOR_KEY_PROJECT_V1=...
```

Conditions are `BLOCKING` or `INFO`, with paired/clustered intervals and thresholds. Pre-registered
Holm families must be complete before `require_significant` can pass. `factorials` evaluates the
`2×2` interaction `(Y11-Y10)-(Y01-Y00)`. GT/cohort/weight mismatches, missing evidence, an
incomplete family, or an invalid validator signature return `UNKNOWN` and refuse promotion.
`INFO` failures remain in the report without blocking. The scalar champion is selected separately.
The optional HMAC validator signs the canonical JSON payload containing `status`, `mode`,
`gt_digest`, `evidence_digest` and `contract_digest`. The latter hashes the contract with
`validator_receipt` omitted. The receipt repeats the signed verdict and mode and includes the
payload SHA256 and signature. A missing or mismatched binding produces `UNKNOWN`.

The command prints the deterministic verdict digest and exits `0` for `PASS`, `1` for `FAIL`, `2`
for `UNKNOWN`. `POST /api/composite-gate` and MCP `composite_gate` return the same verdict/digest.

---

## `init`

Scaffold a documented config template (YAML) you can edit and run. The template leads with the task
and active values for the common knobs, then lists every remaining setting commented out at its
default. Active template values override matching `LOOPLAB_*` variables until edited or removed.

```bash
looplab init [--out looplab.yaml] [--kind dataset] [--force]
looplab run looplab.yaml
```

---

## `run`

Start a new run, or continue one if the output directory already has events. Ways to say what to
solve:

```bash
looplab run --goal "predict target; data is in ~/proj/data"   # Genesis authors the whole task
looplab run config.yaml                          # one file: task + settings + out
looplab run task.json --max-nodes 20             # a bare task file + flags (needs a live endpoint)
looplab run --kind dataset --goal "..." -s backend=llm        # pin the kind, Genesis fills the rest
```

A config file may be **unified** (top-level `task:` / `settings:` / `out:` keys) or a **bare task**
(the whole file is the task — the form every example in `examples/` uses). YAML and JSON are both accepted.

**Genesis (author the task from a plain goal).** Pass `--goal` and the LLM authors the task. This is
the CLI planning surface; the Web **New run** flow uses the owner Assistant's `propose_run` tool and
the TUI uses `/api/genesis`. Three ways to AUTHOR a plan; one shape for the plan itself since
2026-09-08 — `core/run_proposal.py::RunProposal` owns the proposal fields, the `/api/start` body,
the run-id slug and the launch-settings filter, and all three surfaces share task-adapter validation
and backend-default authority. Web additionally submits a reviewed `/api/start/preflight` token; the
TUI asks `/api/validate` (the same funnel, answered as a verdict) on every draft and binds its
`/api/start` to the token it returns; CLI validates directly. The CLI announces its choice
(`Genesis -> kind=…`) and then the PLAN itself — run name, task, goal, the settings knobs and the
rationale, in the same lines the TUI's proposal panel renders — before launching, and:

- picks the `kind` from your words — *or* stays within the kind you **pin** with `--kind` (it doesn't
  skip Genesis, it constrains it; what the run does within a kind depends on the model);
- reads **where your data lives** straight from the goal — one path or several, a file or a folder —
  and authors the data mounts, so you don't need `--data` (it remains an optional shortcut);
- defaults the backend to `llm` for a generative kind (`dataset`/`repo`/`mlebench_real`/…). Since
  2026-08-04 `llm` is also the GLOBAL default (`core/config.py::Settings.backend`), so the offline kinds
  (`quadratic`/…) no longer fall back to a model-free run on their own — pass `--backend toy` when you
  want one. (The Web UI's genesis card applies the same default — an explicit backend, wherever set,
  always wins.)

Genesis needs a reachable model (it reasons about your goal). Add `--no-genesis` to build the task
from the task flags (`--kind`, `--goal`, `--direction`, and `--data`) without a model, or run a
complete file with no `--goal`. `--set` only changes engine settings.

| Option | Default | Description |
|---|---|---|
| `[CONFIG\|TASK]` | *(optional)* | Config or task file (YAML/JSON). Omit it and build the task from the flags below. |
| `--goal TEXT` | — | Task goal in plain words (build a task with no file) |
| `--kind NAME` | — | Task kind (`quadratic`, `dataset`, `repo`, … — see [Tasks](tasks.md)). With `--goal` it **pins** the kind for Genesis; omit it to let Genesis pick. |
| `--genesis / --no-genesis` | on | With `--goal`, let the LLM author the task (pinning to `--kind` if given, and reading data locations from your words). `--no-genesis` builds it from the explicit task flags (`--kind`, `--goal`, `--direction`, `--data`); `--set` remains an engine-settings override. |
| `--direction min\|max` | — | Optimization direction |
| `--data PATH` | — | Shortcut for a **dataset**'s data path or a **repo**'s path (rejected for other kinds); under Genesis you can instead name the location(s) in `--goal` |
| `-s, --set KEY=VALUE` | — | Override an engine setting (repeatable); same keys as `settings:` / `LOOPLAB_*`. **Not quite "any"**: the credential fields `llm_api_key` / `llm_api_key_base_url` are refused, so a secret never lands in shell history or the resolved snapshot — set them via `LOOPLAB_*` env or the secret store. Because of that split, `-s llm_base_url=…` moves the endpoint but **cannot** move the key with it: set `LOOPLAB_LLM_API_KEY` + `LOOPLAB_LLM_API_KEY_BASE_URL` to match, or the run refuses (see [moving a run to a different endpoint](llm-and-agents.md#moving-a-run-to-a-different-endpoint)) |
| `--out DIR` | the file's `out:` or `runs/run_local` | Run directory (created if missing) |
| `--max-nodes N` | `8` | Node (candidate) budget for the search |
| `--backend toy\|llm` | `llm` | Role backend: offline optimizer or a live LLM. **Default changed toy→llm on 2026-08-04** (operator decision, `core/config.py::Settings.backend`) — pass `--backend toy` for an offline run |
| `--model ID` | `qwen3:8b` | LLM model id (when `--backend llm`) |
| `--developer-backend NAME` | `default` | Delegate the Developer to `opencode` / `aider` / `goose` / `continue` |
| `--agent-cmd PATH` | — | Override the external agent's launcher/path |
| `--validate-agent / --no-validate-agent` | on | Validate external-agent output, retry with feedback, then fall back to the task's original in-process Developer (LLM writer, deterministic/template Developer, or repo baseline) |
| `--agent-patch-gate / --no-agent-patch-gate` | on | Run the agent in a git worktree and surface-gate its diff |
| `--agent-surface GLOBS` | `*.py` | Comma-separated edit-surface allow-list for the agent |
| `--knowledge-dir DIR` | `~/.looplab/knowledge` | Notes directory for agentic retrieval (grep/kb_search/read tools). The flag overrides the Settings/env default. |
| `--memory-dir DIR` | `~/.looplab/memory` | Cross-run case-memory directory. The flag overrides the Settings/env default. |
| `--max-seconds SECS` | — | Wall-clock budget; the run aborts cleanly when exceeded |
| `--ablate-every N` | `0` | Run ablation-driven refinement every N improvements (0 = off) |
| `--confirm-top-k K` | `0` | Confirm the top-k candidates under multiple seeds before finishing |
| `--confirm-seeds N` | `0` | Number of seeds for the confirmation pass |
| `--require-approval / --no-require-approval` | off | HITL: pause for `approve` before finishing. `--no-require-approval` is the explicit off form (it is the default, so it only matters when a config file / `LOOPLAB_REQUIRE_APPROVAL` turns approval on) |

> `--crash-after N` is a hidden test hook that hard-exits after N evaluations (used to demonstrate
> crash-resume).

**Examples**

Every example below that does **not** pass `--backend toy` needs a reachable LLM endpoint: `backend`
defaults to `llm`, and the [endpoint preflight](llm-and-agents.md#endpoint-preflight-before-a-run-starts)
refuses the run (exit `2`, one message — see [exit codes](#exit-codes-a-refusal-is-not-a-crash))
before the event log exists if the model is not there. (The run
directory itself is created first, to take `engine.lock` — but the refusal lands before any event,
`config.snapshot.json` or `task.snapshot.json` is written, so there is no half-started run to clean up.)

```bash
looplab init && looplab run looplab.yaml                  # scaffold a config, edit, run
looplab run --no-genesis --kind quadratic --goal "minimize x^2+y^2" --direction min --backend toy   # no file, no LLM
looplab run examples/toy_task.json --out runs/demo --max-nodes 14 --backend toy
looplab run examples/toy_task.json -s policy=asha -s n_seeds=5 --backend toy   # --set non-secret settings
looplab run examples/code_regression_task.json --backend llm --max-nodes 6
looplab run examples/regression_task.json --backend llm \
    --knowledge-dir examples/knowledge --max-nodes 6
looplab run examples/repo_task.json --backend llm --developer-backend opencode
```

**Start from a prior run's champion** (doc 67 67.2). `-s seed_from_run=PATH[#NODE]` makes a prior
run's node — its champion by default — the new run's first experiment: `looplab run` imports its
code, files and idea as an operator inject before the engine starts, the engine evaluates it under
THIS run's own protocol, and its `origin` receipt carries a verdict (`engine/seed_from_run.py::
seed_verdict`), comparing the two tasks as their adapters dump them: `same` only when they declare
the same evaluation in every field but the goal, the task id and the direction; `different` when
the evaluation contract (command, reader or paths) or the direction differs, named; `unknown`
otherwise — any other declared difference (stages, the eval `env`, a timeout), a differing or
unrecorded `eval_env` or `holdout_fraction`, or a task no adapter reads whose declared evaluation
does not already differ, each named. PATH is a run
directory, or a sibling run's id under the new run's runs root; a trailing `#<integer>` names the
node when the text before it is a run; a blank value is off. A bad source is refused (exit `2`)
before the run directory is created and before Genesis runs: no run there, a corrupt log, no
champion, a withdrawn node, nothing to import, or what the engine's own inject validation refuses. A
champion ranked in the other direction is refused before Genesis too when `--direction` or the task
file settles the direction, and after Genesis otherwise. The setting is recorded in
`config.snapshot.json` as the `<run dir>#<node>` it resolved to. On a directory that already has
events it is ignored — a resume never re-seeds — and the snapshot keeps what the run was born from.
The web start route admits only a run of its own runs root (by the server's own run rule), takes the
seed from the launch alone — never a saved default — and answers a bad one at `/api/validate`
(`ready: false`, `status: 422`, `invalid_seed`). A Replay re-seeds from the row the run was born
with, frozen before anything is archived and appended verbatim — never resolved by path again, so a
source deleted or Replayed since changes nothing; a per-run config edit may clear the seed (the
Replay then starts unseeded), never change it. A birth row the Replay could not re-seed from (one its
own child would refuse, or one over the staging bound) is refused with `409 replay_seed_unusable`
before anything is archived; clearing the seed Replays the run unseeded.

**Exit codes.** `run` and `resume` share them, because a wrapper, a CI step or an `&&` chain reads
the status and nothing else:

| Code | Meaning |
|---|---|
| `0` | The run made progress: it evaluated at least one experiment, or it is **frozen and resumable** — paused by `looplab stop`, by the developer-crash breaker, or by the provider breaker. A pause is not a failure; `looplab resume` picks it up |
| `1` | The command failed: the run **finished having evaluated nothing** (0 experiments and no champion — see below), the engine aborted with a fatal error (the traceback lands in `engine.stderr.log`), or `resume` gave up waiting for the previous owner's `engine.lock` |
| `2` | The command was refused before the run started: a bad flag or setting, a run dir that holds a different task, a Genesis goal it could not author a task from |

The "finished having evaluated nothing" case is a real failure that used to be reported as success.
A run whose first candidate builds all fail — five HTTP 429s from the provider is the measured case —
finishes cleanly, writes a report whose own text says *"No experiments have been evaluated yet"*, and
has nothing to report on. It now says so on stderr and exits 1:

```
run runs/demo finished with no evaluated experiments (reason=time_budget) — there is nothing to
report on. Check the run's `run_finished` reason and the last `card_build_done` / `node_failed`
rows in events.jsonl.
```

Only a **finished** run is judged this way, and only when the command could actually have run
experiments. Two cases still exit 0 with nothing evaluated:

- a run that **stopped or auto-paused** — the answer is `looplab resume`, not a failed build;
- a `run`/`resume` that landed on a **wrap-up boundary** and could only complete an existing
  finalization ([`finalize`](#finalize)). It was forbidden from proposing, so the emptiness belongs
  to the run that ended earlier; a non-zero exit there means the wrap-up itself was refused.

---

## `resume`

Resume a crashed or incomplete run by re-entering the loop. State is rebuilt from the complete durable
event prefix, and fulfillment receipts prevent already-recorded requests from being served again.
External effects and cross-run sidecars have narrower per-operation recovery contracts; resume does not
promise exactly-once behavior for work that has no durable receipt.

```bash
looplab resume RUN_DIR [OPTIONS]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Existing run directory to resume |
| `--task-file PATH` | the run's `task.snapshot.json` | The run's task file; relative paths read against its directory |
| `--max-nodes N` | from the snapshot | Override the node budget on resume |
| `--drain-only` | off | Evaluate only what a reset or an interruption left owed, then pause (see below) |

**A finished run with nothing left to do is not reopened.** When no node can be minted or evaluated
under the settings the command carries — the engine's own ceiling, `max_nodes` plus any
`budget_extend` — `resume` and a repeat `run` on the same `--out` print `already finished: 6/6
experiments …` with the command that raises the budget, and append nothing (reopening re-ran the whole
finalization, paid on a model run, for no new experiment); `stop` on a finished run prints `already
finished; nothing to stop`. A raised `--max-nodes` or an Assistant budget extension continues as
before (`looplab/engine/run_capacity.py`, doc 75 UX-05).

**`--drain-only` finishes the owed evaluations and stops** (doc 68 68.3a). It evaluates every
pending node a reset re-opened or whose evaluation started and never finished
(`engine/run_boundary.py::drain_owed`) through the ordinary dispatch — its own repairs included —
with no deep research overlapping it, and prints what it owes before it starts. A node the search
built and has not dispatched yet (a Card's speculative build) stays pending for the next resume:
whether it runs at all is a search decision. No node is created, no queued fork, inject, confirm or
ablation is served (they stay queued for the next resume), no Strategist or research cadence runs,
and the end-of-search ladder (confirmation, the noise floor, finalization) is never reached. A reset
from `implement` or `propose` is still rebuilt: the operator asked for that node.

Every way it stops is a PAUSE with a stated reason, so a later plain `resume` continues the search:
nothing owed is left (`drain-only resume: every reset or interrupted evaluation reached its terminal`
— evaluated or failed, see each node); the run's eval budget is spent or this invocation's time
budget ran out — which would otherwise FINALIZE the run — naming the nodes left unevaluated (for the
eval budget, raise `max_eval_seconds` in the run's `config.snapshot.json` and drain again: a plain
`resume` finalizes on the same budget; the time budget is per invocation, so draining again is the
remedy); or a dispatch admitted none of what is owed. With a time budget it hands one eval width
(`eval_parallel` evaluations) per turn, so the clock is asked between batches. A pause or stop
already recorded still wins, and the systemic-failure stop — every node failed — never finishes a
drain. It refuses before appending anything (exit `2`) when a
finalize is pending; when a resume is pending (its engine would consume it, then pause); when
lifting a pause or a finish would open a new search epoch after a holdout disclosure, re-queuing
every evaluated node; and when owed nodes were RE-QUEUED by that rotation rather than reset — after
a disclosure one reset re-opens every incumbent for a full re-evaluation, and it names them; and,
on a host-graded run started before doc 68 68.3c, when lifting its finish would re-carve the holdout
split or it was already re-carved since an incumbent was measured — the drained node would be ranked
against incumbents measured on other rows. A run started since re-carves its split only when a
disclosed holdout is consumed, so a plain reopen keeps the rows (`RunState.split_salt`) — and only
a holdout that scored the engine's own hidden partition counts: an MLE-bench private grade or a
withheld scorer (`partition_disclosed: false` on its row, doc 68 68.3d) burns none of the search's
rows, so lifting after it re-queues nothing and the drain is not refused for it. It does
nothing when nothing is owed (exit `0`; a `node_reset` re-opens a finished run itself); any other
finished run that still owes work — the eval budget finalized it with a reset node pending — is
lifted and drained. The mode belongs to that one invocation and is not
recorded as the run's.

Where the owed work comes from: an evaluation a crash interrupted, a reset recorded while no server
will drive the run, or the Inspector's **re-score, then pause**: a `node_reset` command with
`drain_only`, whose worker starts this very `resume --drain-only` instead of a plain resume (doc 68
68.3b). The server asks the same refusals first — on the log plus the reset it would append — so a
drain it admits is one this command drives: refused at submission it records nothing, and refused at
the re-check before the spawn it leaves the reset recorded for a resumed search. A command sent while
the drain runs that it does not serve (a fork, an inject, a strategy) is acknowledged as deferred and
settles at once, marked `deferred_to_next_search`: it waits for the search that follows, and neither
blocks a stop nor starts that search itself.

The original launch settings are restored from `config.snapshot.json`, so run-only flags are not silently
dropped. Seven comparison/selection fields (`card_driven_selection`, `speculation_depth`, `holdout_fraction`,
`holdout_select`, `select_verifier`, `select_verifier_samples`, `verifier_ci_tie`) are then restored
from the folded `run_started` record;
`trust_gate_changed` owns later trust-gate edits. Those event-pinned semantics win over a stale or hand-edited
snapshot.

**A snapshot key this build does not know is refused, not dropped.** `resume`, `finalize` and the
server's Replay spend the run's money under these settings, so a key that is neither a current
`Settings` field nor one this build retired (`core/config.py::RETIRED_SETTINGS`) stops them with one
line at exit 2 naming the key — it was written by a newer LoopLab (or hand-edited), and loading it
would silently drop what it controls, a spend cap among them. Upgrade LoopLab to continue the run.
Read-only commands (`inspect`, the diagnostics, the server's config view) still load such a
snapshot. The snapshot's format marker moved to v3 for the same reason, so a LoopLab from before this
rule refuses today's snapshots outright instead of dropping the 53 settings added since v2.

**The concurrency WIDTHS are pinned too, and AUTO is what makes that safe.** `eval_parallel` and
`llm_parallel` ship the AUTO sentinel `0`, and `speculation_depth` spells the same thing `-1` —
which it has also **shipped** since 2026-08-05 (`0` is its explicit off switch). AUTO resolves off
the **live box** (`_detect_gpu_ids`) — one evaluation per
detected GPU, an LLM/build width derived from that, one prefetch per evaluation lane.
`config.snapshot.json` therefore stores your *intent*, never the treatment the log
was written under, so before this was pinned a 1-GPU run resumed on a 2-GPU host silently doubled its
eval concurrency and flipped the build spine from the serial one to the concurrent-append seam
mid-log. `run_started` now records the **resolved integers**, and resume applies one rule per axis:

| How the axis was spelled on the resume command | What resume does |
|---|---|
| **AUTO** (`0` for the two widths, `-1` for `speculation_depth` — each of them that axis's default) | **Adopts** the width the log pinned — including on a *smaller* box. One treatment spans the whole log; a width above what the hardware can serve is bounded by the resource scheduler, not by silently rewriting the treatment. For `speculation_depth` the value adopted is the **effective** one — the run-start pin capped by every `speculation_depth_settled` row — not `run_started`'s alone: AUTO may ratchet the depth down mid-run once the run has measured its own evaluations (see [Adaptive AUTO depth](configuration.md#adaptive-auto-depth)). The two are separate folded facts, which is what lets AUTO's own adaptation be adopted while an operator's disagreement is still refused; a *spelled* depth never adapts at all. |
| An **explicit** width equal to the pin | Proceeds unchanged. For `speculation_depth` that means equal to what `run_started` pinned — a run that has since ratcheted itself down is accepted and still executes at its settled depth, because the ratchet is durable and no resume flag lifts it. |
| An **explicit** width that disagrees with the pin | **Fails closed**, naming the axis and both values, and writes nothing to the log it declined to trust. For `speculation_depth` the message names the launch pin and, when they differ, the depth the run settled to as well. |
| Any width, on an axis an operator already retuned mid-run through a durable `budget_extend` control event | **Left alone.** That override is re-applied every loop, so the launch flag has no effect on the running width and refusing over it would be a false alarm. |

A log written before widths were pinned records none, and resume then keeps this process's own startup
resolution — byte-identical to the pre-pin behaviour, because inventing a width for a legacy log would
be exactly the re-derivation the pin exists to prevent.

**A positive-depth run pins its speculation LANE, not a receipt.** On any workload other than the shipped
quadratic Toy adapter the run takes the **product lane**: `run_started` pins the search *treatment*
(`card_driven_selection`, the resolved `speculation_depth`, the `greedy` policy scope) plus a lane token,
and deliberately **not** the whole-source implementation digest — that digest hashes every shipped `.py`
file, so a comment edit or a `pip install -U` would otherwise make a half-finished run permanently
unresumable. Resume compares the lane, so a product-lane run stays resumable across source changes.

- **Do not add `speculation_gate_receipt` to a resume command to make it work.** Off the calibration lane a
  receipt authorizes nothing and pins nothing: a valid one is accepted and ignored, an invalid one is
  *declined* (the run proceeds in the product lane) rather than raising. Adding or dropping it changes
  nothing about whether the resume succeeds.
- Runs started by an older build that *did* record a receipt's identity on a product-lane workload are
  **adopted** on resume — that precise legacy shape (no calibration fields, no runtime-scope pin, same
  depth and policy scope) keeps working instead of being stranded forever.
- Only a **receipt-carrying replay of the Toy calibration workload** binds a receipt. There resume pins the
  receipt's self-digest, the implementation digest and the runtime-scope digest, and fails closed on an
  absent/stale/forged receipt or a changed Settings/roles/sandbox envelope. Re-measuring that lane costs
  minutes, which is why it can afford the strict pin.
- A resume that *does* fail closed names the specific pin that moved, and refuses **without writing
  anything** to the log it declined to trust. Re-run with the launch settings the log pinned rather than
  editing them on the resume command.

**Grandfathering.** `resume`/`finalize` re-validate the run's own `task.snapshot.json`, and a run that
already exists must stay resumable even when its recorded spec is one a newer validator would refuse at
submit. Those refusals are printed as `warning: …` on stderr instead — the diagnosis survives, only the
refusal is dropped (see the `eval.metric.path` note in [Tasks](tasks.md)).

**The LLM preflight depends on what this resume can DO.** A resume that lifts a finished or
stopped run back into the loop will propose again, so an unreachable endpoint — or an unusable
credential — is refused exactly as on `run`. A resume that lands on a wrap-up boundary — the run has an
incomplete terminal projection, or a pending finalize — can only complete that wrap-up, so the same
gates warn instead and name what the missing model costs; see [`finalize`](#finalize).

Which of the two it is **is decided under the run's singleton lock**, together with the decision to lift.
That matters because `resume` may have to *wait* for the lock: when the run is stopped, finished or
mid-wrap-up, a previous owner can still be in its finalization tail, and this command waits up to 600 s
for it (echoing `waiting for the engine lock on … — the previous owner is finishing up` while it does).
The wait exists precisely to let that owner **finish its wrap-up** — the transition from "wrap-up only"
to "liftable". Deciding before the wait meant a `resume` that had warned about a dead endpoint could
come out of the wait, find a plainly finished run, lift it, and spend the remaining budget on identical
empty fallback nodes at exit 0. So nothing is decided until the lock is held, and the promise is
re-checked once more immediately before the loop starts: if the run was lifted out from under a wrap-up
in between, the command refuses and tells you which one to run instead.

---

## `stop`

Freeze a run **without** finalizing it — no end-of-run report, lessons, or cost roll-up. A live
engine stops *starting* work on its next loop iteration, lets every evaluation already running
finish, and then exits; the run stays resumable (`looplab resume`) or you can `finalize` it later.
The `pause` it appends names itself as the reason (``operator stop (`looplab stop`)``), so the run's
`stop:` line says who froze it.

**Ctrl-C in `looplab run` / `looplab resume` is a stop too.** Once the engine loop has stopped, the
interrupted command appends the same `pause` with the reason
``operator interrupt (Ctrl-C in `looplab run`/`looplab resume`)`` — so a server started with
`LOOPLAB_UI_AUTO_RESUME=1` leaves the run alone instead of restarting (and spending on) it, and
`looplab resume` continues it exactly as after a stop. Only SIGINT does this: a SIGTERM (a container
restart, the server's engine reaper) or a SIGKILL leaves the run in progress, which is what
auto-resume exists for. Nothing is appended for a run that is already paused, finished or being
finalized, and a failure to append never hides the interrupt.

**A stop never kills a running evaluation.** An evaluation that scores writes its result as usual,
and so does a failure the engine closes BEFORE its repair decision: a live watchdog's kill for a
reason the repair loop does not take (`asha_underperforming`, `monitor_broken`), a refused metric
reader, and a failure a deterministic salvage rung recovers — which, with `metric_salvage_repair` on,
still spends one Developer repair on its cause. Every other failure buys no triage and no repair
while the stop is pending: it stays pending with no terminal, and `looplab resume` re-runs its code in
full where its repair chain stood. So `stop` is already "stop after the current node": `--wait` is how
you wait for it, instead of watching the log or the process table.

**Nor does it cut short a paid call already running** — a Researcher proposal, a novelty check, a
build: it finishes, and its result is refused. What the stop refuses is new paid work that holds no
reservation yet, and not only at the loop's next iteration: a create turn asks before each proposal,
each foresight-panel member and ranking, each novelty re-proposal and each build it has not reserved;
a node reset asks before its re-proposal and its rebuild; an ablation asks before its probe pass and
before its refinement. Two things are let finish on purpose. A Card lane the serial path already
CLAIMED is still built — its node ids were reserved together before the first build, a reserved slot
is spent whether or not it is built, and cutting the lane would lose a slot of `--max-nodes` for good
(the nodes land pending; `looplab resume` evaluates them). And an ablation's probe pass already
running completes, because its measurements are one record. A proposal that was paid for and then
refused is counted as one `phase_progress` beacon (`stage: build`, `phase: discarded`,
`reason: run_is_stopping`); nothing folded is written for it. If `--wait --timeout` gives up, it
names what the engine is still finishing — the running evaluations, else the newest step the log
shows the current engine opened and never closed (e.g. `node 33 improve build propose`), else that
the log shows none.

**A plain stop does throw away Card builds still running**: a halted head is closed
`run_is_stopping` and the finished result is discarded. `--drain-builds` keeps them — every build
already running finishes and **commits** its node (it lands pending; `looplab resume` evaluates it),
nothing new is elected, and a request no producer is running for is closed as before. It rides the
`pause` row as `drain_builds: true` and applies only while that pause stands, never to a finish or
an abort. With `--wait` it also names the builds it is waiting on and says, per Card, whether it
committed a node.

The drain is bounded by what it can still commit. A build the eval-seconds budget no longer admits,
or one no node slot can take, is closed (`eval_budget_exhausted` / `run_is_stopping`) rather than
committed or waited on; a build whose request is already closed is not waited for; and a spend ceiling
the run is about to stop on turns the drain into a plain stop.

A drain rides only the stop that **halts** the run: on a run already paused, finished or being
finalized the flag is refused (exit `2`, nothing appended), and if the engine pauses the run in the
instant before the stop lands, the stop is recorded but the command says the drain did not take effect
(exit `1`). **Any later pause cancels a drain** — a plain `looplab stop`, or an engine auto-pause
such as a provider outage, whose builds would otherwise run on against a dead endpoint and fail in a
way that bars their Cards. The builds still running are then closed as a plain stop closes them, and
`--wait` says the drain did not hold to the end.

A build that a KILLED engine left behind (no drain) is quarantined `producer_failed` on resume,
named `skipped_reason: unreconciled_after_restart` — only when its attempt receipt predates the
resuming engine's start, so a give-up of the engine's own process is never mistaken for a restart;
one such close leaves the Card speculatively electable, a second close of any kind sends it to the
serial lane as before.

```bash
looplab stop RUN_DIR [--wait [--timeout SECONDS]] [--drain-builds]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory to stop |
| `--wait` | off | Block until the engine has exited (it releases `engine.lock` after its running evaluations land), printing which node(s) it is waiting on every 30 s and how each ended |
| `--timeout SECONDS` | `0` (no limit) | With `--wait`: give up after this long, exit `1`; the stop itself stays recorded and is still honoured, and the message names the builds a drain is still waiting on. Refused (exit `2`, nothing appended) without `--wait`, or when negative or not finite (`nan` would never be reached) |
| `--drain-builds` | off | Let every Card build already running finish and commit its node before the engine exits, instead of discarding it. Refused (exit `2`, nothing appended) on a run already halted; cancelled by any later pause |

`--wait` exits `0` once the engine is gone — the lock has to stay free for a second, so a
`looplab resume` already waiting on it, which takes it straight back and lifts the stop, is waited on
rather than missed — and within about a second if none was running. It exits `1` if it timed out,
cannot observe the lock at all (a filesystem without working file locks), or the stop stopped
standing. That covers three cases:

- A later `resume` lifted it.
- A resume request is pending. A LoopLab server whose root is the run's parent directory serves it by
  starting an engine, provided it can read the run's task snapshot. It does so at its startup, when
  it lists the runs, or once the current engine exits; `looplab resume` serves it too. A pending
  *finalize* request is named as one: it wraps the run up rather than lifting the stop.
- A server command that starts an engine is still unsettled in the run's `.commands/`, with a worker
  that showed life in the last 30 s. The pulse is the fresher of the worker's `.executing` claim and
  the record's `updated_at`.

Such a command (`node_reset`, `budget_extend`, …) is one the engine did not acknowledge, because its
loop had already left for the drain when the command landed. Its worker waits for the exit, then runs
`looplab resume` if the exit comes inside the command's own observation deadline (20 min from
submission by default). A command whose acknowledgement is already in the log starts nothing and is
not counted; this check reads the acknowledgement by the server's own rule, so it can never count a
command the server would settle `succeeded`. Nor is one past its deadline counted: the server settles
it `timed_out` without starting anything, never driving it again. Nor is a QUEUED intent — a fork, an
inject, a forced confirm or ablation, a deep-research request, a strategy pin, a budget extension, an
approval — on the run this stop paused: the server settles it `deferred_until_resume` and starts
nothing, so it waits for your resume (doc 69 69.30) — unless it already started a child of its own,
which is counted as it always was. On a stopped run that has FINISHED the stop does not hold such an
intent (a finished run is not paused away), so it is counted: the server starts the engine for it.

A command that settled "engine start uncertain" in the last 30 s counts too, since its child may
still be starting. So does an unsettled command past its deadline that already started a child which
has not taken the lock: unless the server can tell that the child died, it settles such a command
"engine start uncertain" when it next reads it, and this check cannot tell either.
So does anything this check cannot read for its own reasons: a `.commands/` it cannot list, or a
record past its 32 MiB bound. The server's own records stay far below that bound, even with every
non-ASCII character escaped.

Three `note:` lines keep the exit at `0`:

- **A stale command.** An unsettled command no worker has driven for 30 s (a server killed
  mid-command) starts nothing now, but nothing cancels it before its deadline. A LoopLab server that
  reads it again re-drives it, starts an engine and lifts the stop. That happens on a GET of the
  command, which the UI makes when the same action is submitted again. For a `restart`, it also
  happens when the next server starts on the run's parent directory.
- **An older "engine start uncertain".** It is named for the detached child it may have left, which
  lifts the stop if it takes the lock. The same goes for an expired command that started a child
  and has had no worker for 30 s.
- **A record no server can read.** This means one that is not JSON, not an object, not UTF-8, or is a
  symlink. It starts nothing, but it blocks every later command on the run until
  `POST /api/runs/<run>/resolve-activity-claims` quarantines it.

The pulse is advisory: a server killed in the last 30 s still reads as coming.

## `finalize`

Stop a run **and** run the end-of-run wrap-up (report, cross-run lessons/case, cost roll-up,
`tree.html`). Works whether the run is live or already `stop`ped, and is idempotent. If no engine is
driving the run, `finalize` re-enters the loop itself to produce the wrap-up.

```bash
looplab finalize RUN_DIR [--task-file TASK.json]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory to stop and wrap up |
| `--task-file PATH` | `RUN_DIR/task.snapshot.json` | Explicit task definition for recovery of a legacy run whose canonical task snapshot is absent |

**A dead LLM endpoint does not block the wrap-up.** `backend` defaults to `llm`, and the
[endpoint preflight](llm-and-agents.md#endpoint-preflight-before-a-run-starts) refuses a run whose model
is unreachable — but a run that is already over makes no proposals, so there is nothing there for a
missing model to degrade into a false success. On a **wrap-up-only** entry point the same probe warns
instead of refusing and the wrap-up proceeds:

```
⚠ LLM endpoint unusable while wrapping up: [unreachable] the default target (deepseek-v4-flash at …)
  This run is over, so no proposal can degrade — wrapping it up anyway. What the missing model costs:
    · end-of-run report → the placeholder "(report unavailable)", not the written report
    · cross-run lessons, skills and curation → nothing the model would have authored; …
finalized RUN_DIR — wrapped up WITHOUT the model: …
```

| | Without a reachable model |
|---|---|
| **Still written** | budget summary, diversity archive, case + concept capsule, LLM cost roll-up, `readmodel.sqlite`, `trace.json`, `tree.html`, and the `finalization_finished` completion marker — none of them need a model |
| **Degraded** | the end-of-run report is the literal placeholder `"(report unavailable)"`; nothing model-authored reaches cross-run memory (the reflection note and each curation log still record the run deterministically) |
| **Irreversible** | each step is marked complete once attempted, so bringing the endpoint back and re-running `finalize` is a no-op — which is why the warning is printed **before** the wrap-up runs. Stop there if you want the written report and lessons |

**Neither does an unusable credential.** The gate that runs one step before the endpoint probe —
a key whose endpoint binding is missing or points somewhere else, a role bound to a connection profile
whose `api_key_env` is unset — used to refuse here too, with the same result the paragraph above exists
to prevent: exit 1, not one artifact, and the run stuck at `finalization_pending` with its spend
stranded in `.llm-usage-outbox`. It now warns on exactly the same boundaries:

```
⚠ LLM credential unusable while wrapping up: LOOPLAB_LLM_BASE_URL was overridden without its
  credential.
    this target would call: https://new-endpoint/v1
    but LOOPLAB_LLM_API_KEY (from the .env file) is bound to: https://old-endpoint/v1
    Why this is refused rather than retargeted for you: …
    Fix: move the credential with the endpoint — …
  This one cause is why all 7 of these fail; they share the credential configuration and are not
  7 separate problems: the default target, implement, pilot, propose, repair, researcher, strategy.
  This run is over, so no proposal can degrade — wrapping it up anyway. What the missing model costs:
    …
  The wrap-up below runs with NO credential at all rather than sending this one somewhere it
  is not bound to, so any call it does attempt is refused by the provider, not silently mis-sent.
```

**One root cause is diagnosed once.** Seven roles resolve the same shared credential, so a single
wrong variable used to print seven copies of one sentence — which told you nothing the first copy did
not, and hid *which knob* was wrong behind the repetition. The refusal now names the action you took
(not the state it left behind), the endpoint each side is pointing at, why the key+endpoint pair is
atomic, the exact variables to set together — and lists the affected roles once, underneath.

That last line is the one difference between the two gates. A dead endpoint still lets every client be
*built* (it fails at request time), while an unusable credential fails while the client is being
constructed — so this wrap-up, and only this wrap-up, drops the credential entirely rather than
carrying a key to a host it was not issued for. Your configuration is not modified; fix the pair and
the next command uses it normally.

The wrap-up-only entry points are `finalize`, and a `run`/`resume` that lands on a boundary it may only
complete (`run has an incomplete terminal projection …` / `run has a pending finalize …`). A `resume`
that would **lift** a finished or stopped run back into the loop can still propose, so it keeps the full
refusal — and it classifies the boundary **under the singleton lock**, so a `finalize` that completes
while that `resume` waits cannot turn its warning into a lift (see [`resume`](#resume)).

### This is what a `run_finalization_incomplete` deletion refusal is asking for

A run whose engine died **between `run_finished` and `finalization_finished`** is finished, partly
wrapped up, and owned by nobody. Every destructive whole-run operation refuses it — deletion with
`409 run_finalization_incomplete`, Replay with *"cannot reset run: terminal projections are
incomplete"* — because the quiescence ladder cannot distinguish "these projections are still being
written" from "these projections stopped being written". **`looplab finalize RUN_DIR` is the
supported way out, and it is the whole of it.** It completes the terminal already on disk, appends
no lifecycle event, starts no work, needs no reachable model, and is idempotent; the refusal clears
on the same command and the run then deletes normally.

Two things worth knowing before you type it:

- **It does not clear on its own.** The ladder's other two rungs refuse states that resolve
  themselves — an active command reaches a terminal, a launching engine takes the lock or stops
  claiming it — so *"wait and refresh"* is sound advice for those and a loop for this one. Once the
  owning engine is gone, nothing on the box advances a stalled finalization until you ask it to.
- **The browser cannot do it for you when the run finished by itself.** Dock's *Reattach
  finalization* submits a durable `run_abort`, which ATTACHES to a finalize request already on the
  log; a naturally-finished run never recorded one, so that control is not offered there and the
  workspace prints this command instead (see [the UI guide](ui.md)). A run whose stall began as an
  operator **Finalize** does carry the request, and Reattach still works on it.
- **There is no discard.** `FINALIZE_STEP_ABANDONED` is written by the engine only for a staged
  *error* terminal and no command or endpoint can request it, so the wrap-up cannot be thrown away
  unfinished. Completing it is the only route to a deletable run — which is deliberate: the wrap-up
  is what writes the run's budget, cost roll-up and cross-run case, and a run discarded before that
  takes its own accounting with it.

If the run's engine **is** still alive, none of this applies and you should let it finish: the
deletion path takes `engine.lock` itself before it touches anything, so a live engine is refused
with `engine_running` whatever state its finalization is in.

---

## `repair-log`

Repair an event log with a **mid-file corruption** — a complete corrupt line followed by more valid
records. `events.jsonl` is append-only and a single local writer never produces this, but a FUSE / NFS
/ S3-backed run directory can flip a byte in the middle. Replay stops at the first bad line, so
`run`/`resume` **fail closed** (they refuse to append behind the boundary, which would grow a durable
tail that fold can never see) and point you here. `repair-log` backs up the original bytes to
`events.jsonl.corrupt-<ts>.bak`, atomically truncates the log to its last valid boundary (the
recoverable prefix), and records the repair as a `log_repaired` event. The dropped tail is preserved
in the backup for manual salvage. A torn *final* line (the normal crash-mid-append case) is tolerated
on read and needs no repair.

The run must be **offline**: repair replaces the log with a prefix of itself, and a live engine's
appends are authoritative events a replace would silently delete. The command refuses while
`engine.lock` is held (and holds it for the repair, so one cannot start halfway through); detection,
backup and truncation all happen under the event log's own lock.

```bash
looplab repair-log RUN_DIR
# then: looplab resume RUN_DIR
```

### How you find out you have one

A **sequence discontinuity** produces the same boundary without a single corrupt byte: every line
parses, but the logical `seq` jumps, so the dense-prefix fence ends the recoverable prefix there. A
hand-edited log is the way this actually happens — `runs/rubertlite-dense-retrieval` holds 1,624
valid rows and folds to 20, because five rows were deleted from the middle by hand.

Every **read** surface now states that boundary instead of quietly folding the prefix. On the CLI,
`replay`, `inspect`, `timings` and the exports print one line to **stderr** (stdout stays clean, so
`looplab replay … | jq` is unaffected) and still answer:

```
[INCOMPLETE RECORD] runs/… 's event log stops being readable at line 21: only 20 of 1624 records
are visible to replay and 1603 durable record(s) behind that boundary are NOT included. …
```

Over HTTP the same receipt rides on the run-state envelope, the `/lifecycle` probe and every
run-list row as `source_integrity` (`{"complete": true}`, or `complete: false` with `good_records`,
`corrupt_line` and `dropped_lines`); the UI renders it as an **Incomplete record** banner on the run
and a pill on the list row. Mutating commands are unchanged and still refuse outright.
`good_records` counts **events** — what the fold reads, so it equals the envelope's `event_count`
even where one `append_many` transaction packs several events onto one line — while `corrupt_line`
and `dropped_lines` count physical **lines** of the file (the boundary `repair-log` truncates at, and
the undecoded lines behind it).

The numbers are the honest denominator, not a warning to dismiss: everything else the surface prints
is derived from the readable prefix, and a prefix is **not** evidence that the rest did not happen.

---

## `relocate`

Move a stopped run within one filesystem:

```bash
looplab relocate runs/old-name runs/new-name
looplab relocate runs/old-name runs/new-name --apply --reason "Group this campaign"
```

Lifecycle and stale writers are fenced. No-replace rename
records addresses, `run_uid` and prior event identity; the old name remains reserved.
After interruption, inspect destination and retry exactly. Unsupported renames
fail visibly. Rebind external capabilities: moving grants no score, alias or launch authority.
Readback never proves S3 flush.

---

## `inspect`

Print the folded best result, stop reason, trust scans and comparability key. `--config` adds the raw on-disk launch config snapshot; the effective-config API separately overlays `run_started` pins and the event-sourced
trust gate. A snapshot without an event log is printed as the only available record.

```bash
looplab inspect RUN_DIR            # the result
looplab inspect RUN_DIR --config   # the raw launch snapshot, then the result
looplab inspect                    # no run named: list the runs under ./runs, newest first
```

On a finished run the `stop:` line names the node budget when the plan recorded one (`finished —
node budget spent (6/6 experiments).`), and the `stop evidence:` line is left out once the run's
finalization completed — it only ever said "between phases" there; an interrupted run keeps it.

On a run launched with `backend=toy` whose best experiment tuned nothing (a `dataset` or `repo` task
has no model-free optimizer, so its offline roles run the task's fixed baseline), `run`, `resume`
and `inspect` add a **`note: backend=toy`** line saying the score is that baseline, not a tuned result.

It closes with the run's **trust-scan summary** — how many evaluated nodes carry a `trust_scan`
receipt, and what each bucket means. The unknown bucket is stated first and deliberately: a log
written before 2026-08-19 has no receipts, and "no receipt" means *nobody can say whether anything
looked*, never "clean". See [Evaluation rigor](concepts.md#trust-the-sandbox).

A **`parked:`** line names every queued `inject_node` / `fork` / forced ablation that is waiting
for a node slot — the node budget is spent, counting the slots open Card build requests already
own — with the numbers and the remedy (`budget_extend add_nodes`), until the request is served. It
reads the engine's `operator_request_parked` rows (`looplab/events/parked_requests.py`); the same
fact is a `request_parked` item in the UI's attention inbox. An `inject_node` command reads
`succeeded` as soon as the engine has *observed* it, so this is where "observed but waiting" shows
(doc 68, item 68.8).

A **`copy-out unfinished:`** line names every `eval.artifact_sync` copy whose
`artifact_sync_started` row has no `artifact_synced` receipt — node, lifecycle and `sync_id`
(`looplab/events/replay.py::unfinished_syncs`). While an engine runs that is a copy queued or
uploading; once none does, it was interrupted or its engine ended before starting it, and nothing
retries it: run your copy command for it again. With no engine running the same fact is an
`artifact_sync_unfinished` item in the attention feed.

### The stop account

`run`, `resume` and `inspect` all print a **`stop:`** line, and `inspect` adds a
**`stop evidence:`** line. Both come from `looplab/events/stop_account.py`, which answers one
question from the durable record alone: *why did this run stop, and is it owed more work?*

`finished=False` used to be the whole answer, and it conflated three different states. Measured over
20 real runs, 8 ended with no `run_finished` event at all — 4 auto-paused after a Developer crash,
1 after the Researcher's provider fallback, and 3 were killed from outside by a harness wall. Each
had said why, durably, in `events.jsonl`; the fold kept the class and dropped the sentence. The
twelve that *did* finish were no better: every one folded to `stop_reason="error"`, which reads as a
crash, and not one had crashed — all twelve stopped on the operator's own `llm_budget_usd` ceiling,
which the `run_finished` row named on the same row.

The `disposition` is one of five:

| disposition | means | owed more work? |
|---|---|---|
| `finished` | the run wrote its own terminal | no — but read the detail: a spend ceiling is not a crash |
| `paused` | resumable, with the pausing writer's own words quoted | yes — `looplab resume RUN_DIR` |
| `awaiting_approval` | the run recorded a human gate and stopped there on purpose: `approval_requested` (`require_approval`, the node is named) or an agent-proposed eval spec's `spec_approval_requested` | yes — `looplab approve RUN_DIR`, then `looplab resume RUN_DIR` |
| `no_boundary` | the log has no end in it: the process died without writing one | yes, and only the supervisor that killed it can say how |
| `no_log` | there is no readable event log | nothing to say |

`no_boundary` is deliberately the whole of what the engine claims when it dies without a terminal.
Nothing of ours observed the signal — there is no `SIGTERM` handler, and the default disposition
runs no `finally` and no `atexit` — so naming the cause would be the engine classifying something it
neither did nor computed. That is the same ownership rule the failure classifier applies: the engine classifies what it
*did* or *computed*, never what it merely suspects.

The reason text is a projection of bytes already in the log, so `looplab replay` agrees with the log
it replayed.

## `comparability`

Print, for each run directory, the comparability key its champion's number carries — and **refuse**
when two of them may not be ranked against each other.

```bash
looplab comparability runs/e5small-dr-unified-v2 runs/rubertlite-dr-unified-v8
```

Exit codes are the answer, so a script cannot ignore them:

| exit | verdict | meaning |
|---|---|---|
| `0` | `SAME` | the runs recorded the same key at an authority that may certify it (`measured` — the eval's declared `eval.inputs` bound to their content digests; or `declared` — an operator-written `comparison_contract`). Ranking them is a fact |
| `3` | `DIFFERENT` | provably different keys, different source trees (`substrate`), or different evaluation protocols (profile, scorer, fingerprint) — the per-run lines can print identical keys, and the pair line names what refused — or champions ranked by different objectives (an operator `metric_retarget`, doc 68 68.2). **Refused.** Each value is still printed — it is true of its own measurement — but the ordering between them never was |
| `4` | `UNKNOWN` | at least one recorded no key, or they agree only at the `inferred` authority (two task files that merely look alike). **Not an assent**: a caller that asked for a ranking did not get one |

Every run directory written before 2026-08-20 answers `UNKNOWN`, and that is the honest answer rather
than a gap to be papered over — see [Tasks → `eval.inputs`](tasks.md) for the two ways to make it
decidable, and for the inversion (`unknown` is never `same`) that the whole mechanism turns on.

A retargeted run's line prints its champion's number on the TASK's own metric, with the objective
that ranked it beside it (`metric=0.5 (champion ranked by 'filtered' = 0.45, an operator retarget)`).
The objective is asked FIRST: a pair ranked by different objectives is `DIFFERENT` whatever their keys
say. A directory with no event log has no known objective, so its pairs stay `UNKNOWN`.

Read-only: it folds each log and prints. It writes nothing and touches no memory store.

## `replay`

Read-only: fold the event log into the current state and print it as JSON. This is the
reproducibility check — it has no side effects. `--summary` prints a few lines instead: how many
events were folded, the experiments, and the best one. It does not claim the state "matches"
anything — the log records no digest to compare with; the state is the fold of the log by construction.

```bash
looplab replay RUN_DIR             # the full state, JSON (unchanged; safe to pipe to jq)
looplab replay RUN_DIR --summary   # a few lines
```

## `policy-replay`

Compare a pure selection policy (`greedy`, `evolutionary`, `mcts`) on a fixed recorded proposal tape (`RUN_DIR/events.jsonl` only; read-only, no model or evaluator calls). Full contract and limits: [recorded-policy-replay.md](../audit/recorded-policy-replay.md).

```bash
looplab policy-replay RUN_DIR --policy greedy --n-seeds 3
looplab policy-replay RUN_DIR --policy evolutionary --n-seeds 3 --max-attempts 100
looplab policy-replay RUN_DIR --policy mcts --n-seeds 3
```

| `RUN_DIR [--policy greedy\|evolutionary\|mcts] [--n-seeds N] [--max-attempts N]` | Uses the earliest unused exact recorded operator/parent match; stops on missing dependencies, protocol shifts, resets or unsupported post-terminal gates without imputing metrics. Outputs `coverage`, `replayed_attempts_to_champion` (completed recorded nodes, not physical evals) and SHA-256 input/policy descriptors (regular complete log `<= 128 MiB`; corruption exits `2`; flags cap at `1000`). |

## `readmodel`

Rebuild — or just check — a run's `readmodel.sqlite`, the derived SQLite projection of the event log.

```bash
looplab readmodel RUN_DIR            # rebuild in place, atomically
looplab readmodel RUN_DIR --check    # report coverage, write nothing
```

The engine builds this file once, at the end of `finalize_run`. So a run that is **still going** — or
that crashed — has none at all, and until 2026-08-14 a published one could not say whether it covered
the whole log: a control event appended after the run finished left it silently behind. Two things
changed. The projection now carries a **watermark** (schema version, last `seq` folded, event count,
and a digest of the ordered `(seq, type, ts, data)` prefix — the payload too, so a row edited in
place reads as `stale` — written in the same transaction as the rows), and this
command makes the build reachable at any moment.

`--check` prints `status=current|stale|unknown` and exits **1** unless the answer is `current`. It
fails closed by design: a missing file, a database it cannot open, a missing/duplicated/malformed
watermark row, and a schema version this build does not implement all report `unknown`, never
`current`. Read models written before the watermark existed load exactly as before — their `nodes`
table is untouched — and report `unknown`.

Writing is safe against the engine invariants because a read model is a derived **sidecar**, not an
event: nothing here appends to `events.jsonl`, and nothing in LoopLab ever reads the database back,
so it cannot become cached derived state the engine observes instead of `fold(store.read_all())`. For
a live run the result is honestly a *prefix* — the run appends more the moment it is written, and the
watermark is what says so. A run whose deletion or reset is unresolved (or whose fence cannot be
read) is refused with exit `2` rather than having a sidecar written under the transaction.

## `speculation-gate`

Build the **optional** local rollout receipt for positive-depth Card speculation. It is a maintainer's
BENCHMARK — it re-measures scorer fidelity, hit/divergence rate and normalized regret on the shipped
quadratic Toy adapter — **not a licence**: positive `speculation_depth` runs on any task without one
(see `speculation_gate_receipt` in [Configuration](configuration.md#backend-roles)), and every run gets
the cheap per-run substitute for free in its `budget` receipt. Do not spend these six real-GPU runs to
unlock speculation; spend them only to re-measure the benchmark itself. Supply alternating
depth-0 baseline and positive-depth treatment directories: exactly three pairs, in fixed seed order
`0`, `1`, `2` (six directories total). All six runs use the same `max_nodes`; every treatment uses the
same positive depth. Evidence runs must be created in fresh directories by the source-owned offline
calibration protocol (`looplab run ... --no-genesis --speculation-gate-calibration`). Within each pair
the task bytes and non-placement configuration are exact; between pairs only the integer Toy-task seed
changes. Every run must finish its complete node budget through the effective `CUDA_VISIBLE_DEVICES`
GPU inventory, and every evaluated artifact must create a real CUDA context and allocate/free 4096
bytes through the CUDA Driver API before reporting its objective metric.
The fixed v1 checks cover the exact 15-case scorer-fidelity suite, normalized regret, speculation
hit/divergence rates and non-vacuous trusted concept coverage. A failing gate never writes a receipt.

The repository includes the exact canonical task inputs. Produce one baseline/treatment pair per seed
in fresh directories (shown with admitted depth `1` and budget `12`):

```bash
looplab run examples/speculation_gate_seed_0.json --no-genesis --out runs/seed0-depth0 --max-nodes 12 -s speculation_depth=0 --speculation-gate-calibration
looplab run examples/speculation_gate_seed_0.json --no-genesis --out runs/seed0-depth1 --max-nodes 12 -s speculation_depth=1 --speculation-gate-calibration
looplab run examples/speculation_gate_seed_1.json --no-genesis --out runs/seed1-depth0 --max-nodes 12 -s speculation_depth=0 --speculation-gate-calibration
looplab run examples/speculation_gate_seed_1.json --no-genesis --out runs/seed1-depth1 --max-nodes 12 -s speculation_depth=1 --speculation-gate-calibration
looplab run examples/speculation_gate_seed_2.json --no-genesis --out runs/seed2-depth0 --max-nodes 12 -s speculation_depth=0 --speculation-gate-calibration
looplab run examples/speculation_gate_seed_2.json --no-genesis --out runs/seed2-depth1 --max-nodes 12 -s speculation_depth=1 --speculation-gate-calibration
```

The maintainer-only calibration flag forces the source-owned offline Toy/Greedy/Card profile and rejects
a missing effective GPU, a non-canonical task, ambient receipt authority or a reused run directory.

```bash
looplab speculation-gate \
  runs/seed0-depth0 runs/seed0-depth1 \
  runs/seed1-depth0 runs/seed1-depth1 \
  runs/seed2-depth0 runs/seed2-depth1 \
  --output "$PWD/.looplab/speculation-quality.receipt.json"   # -o is the short form
```

Use the exact absolute path printed by the command as `speculation_gate_receipt`, together with
`card_driven_selection=true`, the receipt's exact admitted `speculation_depth`, and its exact
`admitted_max_nodes`. The printed receipt also exposes `calibration_seeds`, `runtime_scope_sha256`,
the implementation/environment/profile digests, and seven stable GPU fields (`index`, UUID, PCI bus,
name, total memory, display-driver version and CUDA-driver version). It admits only the measured Greedy
policy, deterministic quadratic Toy-task profile and exact tested runtime envelope; it is not authority
for other policies, workloads, task profiles, depths, budgets or settings. Validation re-reads the raw
evidence and binds the current implementation, environment and effective GPU identity, so retain every
referenced run directory. Regenerate after any change covered by the implementation digest or any bound
environment change. That digest covers the PARSED tree of every shipped Python module plus the packaged
settings schema, so a review-only edit — a comment, a blank line, rewrapping, a line-ending conversion —
no longer revokes a receipt (it did until 2026-08-04; doc 25 XP-07). A docstring edit still does, and is
meant to: a tool's docstring is its agent-facing description. `pyproject.toml` is the one member still
hashed as raw bytes, because it does not parse as Python and therefore has no tree to reduce to.

### How long a receipt actually lives, and what to do about it

**Expect a receipt to be dead within days on an active tree, and do not read that as a malfunction.**
It is revoked by **four independent identities**, only one of which is the implementation digest:

| identity | moved by | can a code change help? |
|---|---|---|
| `Settings` field set | **any** field added to or removed from `Settings` — the archived `config.snapshot.json` files in the evidence run directories are compared against the CURRENT set | **No.** Evidence already on disk can never gain a key. |
| environment fingerprint | any `pip install`/upgrade, an interpreter change | No |
| implementation digest | a semantic edit to any shipped `.py` (not comments/formatting) | Only by narrowing what it covers, which was examined and declined |
| GPU inventory | a different box, a changed `CUDA_VISIBLE_DEVICES`, a driver upgrade | No |

Measured on 2026-08-14 against this repo's own 2026-08-04 receipt: **all four had moved**, and the
`Settings` field set had drifted by 17 additions and 1 removal in ten days. Pinning the source digest
and the environment fingerprint by hand still left the receipt refused, so *narrowing the source
digest would not have kept it alive*. If you are debugging a dead receipt, read the refusal message —
since 2026-08-14 it names the first invariant that failed instead of a five-way disjunction.

**The operating procedure is therefore:**

- Do **not** treat a receipt as durable infrastructure. Re-earn it (the six calibration runs above)
  immediately before the toy replay you want it for, not once per release.
- Off the calibration lane, **do nothing at all** — positive `speculation_depth` needs no receipt,
  a stale one is declined into the product lane, and the run proceeds. Nothing is blocked and no GPU
  time is lost. The only thing a dead receipt costs is the ability to replay the *benchmark* under it.
- A run that WAS started in the calibrated replay lane under a receipt (its `run_started` carries
  `speculation_implementation_digest`) becomes unresumable when that receipt dies. That is by design —
  the lane's whole claim is "this evidence describes this code" — and the workload is the offline toy,
  so re-running it is minutes rather than a lost GPU run.

## `timings`

Show where a run's wall-clock actually went — LLM generations vs eval vs repair vs tools, computed
from the `duration_s` of each span in `spans.jsonl` — **per node**, then **run-level**, then
reconciled against the run's real duration. Answers "what is this run spending its time on" at a
glance. Needs tracing on (the default) for the breakdown; without `spans.jsonl` it still reports the
run's duration, then exits 2.

```bash
looplab timings RUN_DIR [--node N]
```

Every row of one report uses one unit, chosen from the run's own wall clock: seconds for a run under
two minutes, minutes otherwise (a three-second offline run used to print `0.0 min` on most lines).

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory (reads its `events.jsonl` and `spans.jsonl`) |
| `--node N` | all nodes | Restrict the breakdown to a single node id (run-level work and the reconciliation are run-scope, so they are omitted under it) |

```
run wall clock 27.9 min (1673.8 s, events.jsonl first -> last timestamp)

experiment #0 — 0.8 min:
  op:score      0.8 min  (1 spans, 93%)
  LLM           0.1 min  (1 spans, 7%)
  …
run-level — 8.7 min:   (no node owns it: researcher / strategist / card producer / wrap-up)
  LLM           8.5 min  (49 spans, 98%)
  op:propose    0.2 min  (5 spans, 2%)
  …

reconciliation vs 27.9 min wall clock:
  attributed   11.3 min  (41%)  sum of the rows above; overlaps under concurrency
  traced        9.9 min  (35%)  wall clock with at least one span open
  untraced     18.0 min  (65%)  no span open — not attributable from spans.jsonl
```

**The sections, and why.**

* **Per node** — unchanged: each node's `create_node` / `evaluate` / `repair` work. An operation
  span's recorded duration includes every nested span, so each row is charged its **self** time
  (duration minus its direct children) and leaf generations/tools keep their full duration.
* **Run-level** — work that belongs to the run rather than to any one node, and therefore carries no
  `node_id`: the Researcher's `propose`, the Strategist consult, foresight ranking, the lesson
  distill/refresh/reconcile passes, the run report, and the **Card-build producer** (whose node does
  not exist yet, which is exactly why per-node attribution is the wrong home for it). These spans
  used to be dropped entirely — on a real 28-minute run that hid 143 of 174 spans.
* **Reconciliation** — the denominator is the run's own wall clock, read from `events.jsonl`'s first
  and last timestamps (see [the `budget` receipt](#the-budget-receipt) below). `attributed` is the
  sum of the rows above and can exceed 100% when the engine works concurrently; `traced` is the
  wall clock during which at least one span was open (a union, so it never can); `untraced` is the
  remainder — work with no span at all, engine bookkeeping, provider waits, and the idle gap while a
  stopped run waits for someone to finalize it. It is reported rather than hidden: a residual you
  can see is a residual you can go and instrument.
* **Run opening** — the head of the run: its first event to its first `node_eval_started`, which
  is by construction the window in which no evaluation of this run was running. Split at the
  boundaries the run already writes — `setup_started -> setup_finished`, the run-opening think
  (`research_attempted -> research_completed`, `trigger=run_start`), the first `propose` span,
  `-> node_created`, `-> node_eval_started` — with the rest of the window named as `unattributed`
  and the two headline numbers stated: *run start -> the run-opening think complete* and *run start
  -> the first propose complete*. This is the phase that is systemically the longest in a run
  (`docs/BACKLOG.md`: the run's own maximum in four of seven measured runs) and the only one that
  cannot overlap an evaluation, so what it costs and how it divides is now a number a run produces
  rather than one someone reconstructs. Everything but the propose row comes from the durable log,
  so a run whose trace was cleared still gets the rest. The propose row is the earliest `propose`
  span that FITS the window, never simply the earliest in the file — the seed path that mints node 0
  opens none, so on such a run the first traced propose belongs to a later node and is already
  running beside an evaluation. Every absence is printed as a NOTE and never as a zero, and the two
  are kept apart: "no `propose` span at all" (turn tracing on) reads differently from "spans, but
  none inside the opening window" (this run cannot answer).
* **Contained failures** — printed only when a span carries one. `core/containment.py::contain`
  stamps the span it ran under with a `contained` count and a `contained` event (the reason and the
  exception type), so a run whose watchdog ticks or agentic calls degraded to their fallbacks says
  so here — `contained failures: N across M span(s)`, then the top reasons — instead of reading as a
  clean run (doc 52 row 14). It is an honesty count, not an error count: the handler's fallback was
  the handler's, and nothing about the run's metrics moved. A run with no stamp keeps the report
  above byte for byte, including every pre-2026-09-06 run on disk.

### tokens

Where the **tokens** went, by phase — the token twin of [`timings`](#timings)' wall-clock breakdown.

```bash
looplab tokens RUN_DIR [--top N]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory (reads its `events.jsonl` and `spans.jsonl`) |
| `--top N` | all phases | Show only the N largest phases; the remainder is collapsed into one stated row, never dropped |

```
        tokens   share   calls         prompt   completion  phase
    28,027,840   25.8%     522     27,143,339      884,501  plan
    27,436,262   25.3%     766     26,556,986      879,276  propose
    19,533,608   18.0%     383     18,640,158      893,450  stages
    18,636,924   17.2%     558     18,358,746      278,178  card_build
    12,263,891   11.3%     259     11,729,850      534,041  inline_repair
       308,166    0.3%      18        288,838       19,328  deep_research
    …

attributed :    108,534,235 tokens over 2,815 generation spans
ledger     :    116,504,162 tokens (llm_usage, the durable record)
residual   :      7,969,927 tokens (unattributed by any span)
```

**The total and the split come from different files, and that is the design.** `llm_usage` in
`events.jsonl` is the durable, replayable ledger: it knows the true total and carries **no** phase,
role or node. The `generation` spans in `spans.jsonl` carry `phase` but live in a sidecar that
replay never rebuilds and that clearing a trace can destroy. So the ledger is the **denominator**,
the spans supply the **attribution**, and the gap is printed — exactly as `timings` reconciles span
durations against the event log's own wall clock.

**Where the residual COMES FROM, and how to find the callers.** The tracer is bound inside
`Tracer.span`, so `tracing.generation` no-ops when no operation span is open — the call is billed and
traced nowhere. Since 2026-08-27 the engine names those sites itself: the first time each distinct
caller reaches that branch it logs one WARNING, `untraced LLM generation: no operation span open at
<file>:<line> in <function>`. So `grep 'untraced LLM generation' RUN_DIR.console.log` lists every
producer whose calls are missing from this table, once each. It is a diagnostic only — no event, no
run state, no decision moves on it.

**Read `residual` before reading the shares.** On the run above it is 6.8 % of the real spend, so
every `share` is a share of what the spans could attribute and not of what the run actually cost. It
is **signed**: a negative residual means the spans over-attribute, which happens when a retried
provider call opens two spans against one billed row, and it is reported rather than clamped.

A generation with no phase is bucketed under `(no phase)`, never dropped — `timings` learned that
the expensive way, having once hidden 143 of one run's 174 spans by dropping the node-less ones.

**Provider prompt-cache hits** (doc 69 69.32). When the provider says how many prompt tokens it
served from its prompt cache — OpenAI's `prompt_tokens_details.cached_tokens` (OpenRouter, vLLM and
LiteLLM speak it too), Anthropic's `cache_read_input_tokens`, DeepSeek's `prompt_cache_hit_tokens` —
the ledger records them as `cached_tokens` and the reconciliation gains one line:

```
cache hits : <cached> of <prompt> prompt tokens (<share>% of the ledger's prompt total) served from the provider's prompt cache
```

and the table a `cached` column beside `prompt` when the spans carry them too. It is the COUNT a
price on a provider that bills a cache hit below a fresh token starts from — not a cost: cache
WRITES, which some providers bill above a fresh token, are not recorded. The share is of the
ledger's prompt total, and neither a floor nor a ceiling on a call's own hit rate: that total also
holds embedding inputs and every call whose provider reports no cache figure, which lowers it, while
a provider whose prompt count excludes its cache reads (Anthropic-native `input_tokens`) raises it;
a phase with none reported shows `-` in the column, never 0. A count larger than the call's own
prompt (a provider counting on another base) is recorded as nothing, and the next spelling is read
instead. Neither the line
nor the column appears when no hit was reported: a provider that reports none and a run recorded
before the field existed both print the report above unchanged, and neither is a measured zero.

**The ledger split at the champion.** Under the reconciliation, a run with a champion gets one more
line — what it spent to *reach* the champion and what it spent *after* the answer was already in
hand:

```
champion   : node 7 landed at seq 1234 — 41,210,558 tokens (unpriced) spent to reach it; 75,293,604 tokens (unpriced; 64.6 % of tokens) spent after it was in hand, over the 9.1 h that followed
```

It is the durable ledger folded up to the champion's terminal event, and the rest of the ledger —
the same fold, so it adds up to the `ledger` line above. Doc 56 §131 computed it by hand over a
benchmark campaign (32.6 % of the money went after the answer was in hand) and no single-run report
could say it. Two things to read it with: work already in flight when the champion landed (a
sibling's build, the confirm phase) counts as *after*, and an `llm_usage` row an outbox drain
appended late sits at the drain's position rather than its call's. Silent when there is no champion
or no ledger, and when the ledger cannot be placed: a pre-ledger log whose only record is a
cumulative `llm_cost` roll-up (written wherever the roll-up happened, often at finalize) says nothing
about when its spend happened, so it gets no split rather than a false one. An unpriced ledger (a
provider that bills nothing through this client) prints `unpriced`, never `$0.0000`; a PARTLY priced
one (a gateway that began pricing mid-run) names its priced calls on each part whose cost sums only
some of them (`$0.1000 over 1 of 2 calls priced`) and prints no cost share. The hours are the window
the *after* spend was made in — to the last `llm_usage` row, not to a comment appended later. A
share is a claim about the whole run, so it is printed only when the per-call ledger covers the whole
run: no cost roll-up before its first row, and that row comes before the run's first node. Otherwise
the parts stand without a share and a second line says why. A ledger whose rows begin only after the
champion landed says what reaching it cost is "unrecorded or nothing", naming both causes the record
cannot tell apart (a run begun on a build without the ledger, or a champion built without a model
call). One that begins mid-run before the champion prints its reach and says it may be a floor. After
a cost roll-up, the reach counts the roll-up, and the line says which parts are floors: spend between
the roll-up and the ledger's first row is in neither part.

**A SECOND table answers "which EXPERIMENT spent it, and was that experiment ever evaluated".**
Phase says which *kind* of work the tokens bought; it cannot say that a particular build was thrown
away. On a card-driven run the command now prints a per-card roll-up under the phase table:

```
        tokens   share   calls  nodes                 card
    97,610,634   28.0%   1,220  2                     card-2
    75,578,374   21.7%     748  0                     card-0
    35,324,049   10.1%     732  3,6 DISCARDED         card-3
    33,557,920    9.6%     593  4,7 DISCARDED         card-4
    10,003,845    2.9%     496  -                     (no card)
    41,389,065   11.8%          built and SKIPPED as stale, minting no node (3 of 12 builds)
    68,881,969   19.8%          built and never evaluated (2 card(s) discarded before dispatch)
```

That last line is the number nothing could report before. On `e5small-dr-unified-v9`, **68.9M tokens
— 21.0 % of the run at 17.6 h — bought builds that were discarded by the Card freshness gate before
dispatch**, and those four nodes are TWO cards each built TWICE, the rebuilds costing more than the
originals (40.9M of the 68.9M).

**It is not a waste report.** A discarded prefetch is the freshness gate doing its job: the build was
paid for, the selection it predicted no longer held, and the node-budget slot was refunded
(`core/models.py::is_unevaluated_speculative_discard`). What the operator gains is the price of that
trade, which had none — and `models.py` described a discard as costing "exactly one Developer call"
until this measurement, where one build is 274-458 generations.

**`DISCARDED` is narrow on purpose.** A card is flagged only when it owns at least one node and
EVERY node it owns was proven an unevaluated discard. A card with no nodes yet is a build in flight,
not a loss; a card with one discarded node and one that ran was evaluated, and the discarded sibling
is the prefetch machinery working.

**The two summary lines are DIFFERENT losses and must not be added up carelessly.** `never
evaluated` is a build that minted a node which the freshness gate then discarded at dispatch.
`SKIPPED as stale` is a build that finished with `card_build_done.skipped == "stale"` and no
`node_id` — it never minted a node at all, so the gate never saw it. On `e5small-dr-unified-v9` only
card-3's 1.2M is in both; net of that overlap, builds that produced no evaluation are **109.0M, 31 %
of the run**.

The stale line exists because the per-card rule is blind to it in both directions, which is exactly
how it was found: card-5's only build was skipped, so it owns no node and carries no flag, and
card-2 reads as a healthy 97.6M row while a third of that spend bought a build the engine threw
away. Rather than widen `DISCARDED` — which answers a different question and answers it correctly —
the skipped builds are priced from the durable log's own `card_build_requested` →
`card_build_done` windows (`events/token_spend.py::token_spend_by_build`), charging a generation to
a window only when its card matches *and* its start lies inside it.

**One of those four refusals no longer fires at all when a producer is still running (2026-08-29),
and the asymmetry is the point.** `_serve_card_builds` closes a head `stale` on four conditions.
Three are facts about the WORLD — the search epoch rotated, the run is stopping, the eval budget is
gone — so a build made for the old world is worth nothing and discarding it is right. The fourth,
`commit_not_allowed`, is `CardSession.open_for_production`, whose own docstring says it answers
*"may this turn still START PRODUCER work"* and justifies itself with "a producer started after a
terminal would hold the session open for the whole of its paid provider call". That argument is
false about a producer already running: committing one starts nothing, makes no provider call, and
holds the session open for no latency at all.

Measured on `e5small-dr-unified-v10`, the first run whose `skipped_reason` could name it — node 2's
terminal set `boundary_owed` at 10:25:29, card-4's head closed as `commit_not_allowed`, and the
producer went on running and **closed its span at 10:27:59**: 38.4 minutes, 248 provider calls,
**12,112,124 tokens, 3.2 % of the whole run**, finishing one second before `card_build_requested`
asked for the identical card again at 10:28:00. All four of that run's committed builds closed their
span at or before their `card_build_done`; card-4 is the only one closed out from under a live
producer. The head is now left open while `_spec_build_inflight` owns it — the same rule the two
crash-recovery closes twenty lines below already follow ("Never strand a live producer") — and the
next turn commits the finished build against a fresh authority snapshot. Finalization cannot wedge
on it: `_terminal_intent` is tested first and wins the reason ladder, so a stopping run still closes
the head as `run_is_stopping` with a producer live.

**How a card is attributed.** A generation span carries no `card_id` — the `card_build` span above it
does — so each generation is charged to the nearest ancestor that names one (4,478 of that run's
4,511 build generations, 97 % of its generation tokens). A `propose` generation resolves to a card
too, and not to `(no card)`: `stamp_proposal_span` puts the card id on the open `propose` span the
moment the card is minted, and spans are written on close. So **a card's row prices the whole
experiment — the proposal that minted it and the build that followed** — which is why it can exceed
the phase table's plan+stages+card_build for that card. Measured on `rubertlite-dr-unified-v9`, all
27,436,262 propose tokens land under a real card and the propose share of a card's row runs
18.2 %-62.0 %. `(no card)` holds what genuinely resolves to none. The section is suppressed entirely
on a run where no card resolves, i.e. every serial-path run.

**Why the phase is not simply stamped on `llm_usage` instead.** That was the obvious fix and it is
the wrong one: `engine/costs.py` appends the row from an outbox drain and a reconcile retry loop as
well as inline, so the phase in context at append time is the phase that *drained* the row, not the
one that spent the tokens. A confidently wrong attribution on a durable row is worse than an honest
one derived from the span that actually made the call.

Note this box's provider is unpriced (`cost` 0.0, `priced_calls` 0), so **tokens are the meaningful
unit here** and the command reports tokens rather than currency.

When a run also carries a `budget` receipt, its `elapsed_s` is printed alongside the computed wall
clock, flagged when the two differ by more than a second. On a run finalized before LoopLab
2026-08-05 they can differ by orders of magnitude — see below. On a current run they differ only by
the tail finalization appends *after* the budget row (diversity/case/steward/cost steps), which the
receipt cannot have seen and this command can.

`spans.jsonl` is a high-volume sidecar (the reason `events/span_index.py` exists) and may be
truncated or absent. Damaged lines are stepped over and **counted** in the output, so a short report
is never mistaken for an idle run; the file is read whole, so peak memory tracks its size (the
accelerated index is deliberately not used — building it would write `spans.index.jsonl`, and this
command is read-only).

### The `budget` receipt

Finalization appends one durable `budget` event per terminal boundary. Its fields:

| Field | Meaning |
|---|---|
| `elapsed_s` | **How long the run took**: the event log's last timestamp minus its first. Read from the log because that is the only record spanning a stop-then-`finalize` process boundary. |
| `process_s` | What the *process that wrote the receipt* measured — the engine loop when the run finished in one process, the wrap-up alone when it did not. |
| `eval_s` | Total evaluation seconds from the fold (`RunState.total_eval_seconds`). |
| `nodes` | Node count in the folded state. |
| `speculation` | The Card-prefetch cost observation (`requested`/`committed`/`discarded`/`charged_discards`, …). |
| `finalize_scope`, `finish_seq` | The finalization scope gate this receipt belongs to. |

Before 2026-08-05 `elapsed_s` was `time.time() - start_time` in the finalizing process, so any run
stopped and wrapped up later — the normal shape for a long GPU run, and the shape the whole wrap-up
policy exists for — reported the duration of its *wrap-up*: a measured ~4.6-minute run published
`"elapsed_s": 0.027`. **Old logs keep the number they were written with**, but every reader can
recompute the truth from the log itself (`looplab timings` does, and prints both when they differ) —
`ts` has been on every event row since the first version of the envelope, so nothing had to be
recorded for it. `elapsed_s` deliberately *includes* the idle gap of a stopped run: that gap is part
of how long the run took, and `timings` names the untraced share of it.

---

**Was the run STARVED?** Since 2026-08-29 the command closes with an eval-occupancy block folded
from `events.jsonl` — not from spans, so it answers on a run whose trace was cleared or never
written:

```
eval occupancy (from events.jsonl, not spans):
  bootstrap    89.7 min  before the first evaluation could start — not starvation
  dead          0.0 min  (0% of the 202.3 min since) with NO evaluation running
  concurrent evaluations — 0: 89.7 min, 1: 144.5 min, 2: 57.8 min
  2 evaluation(s) still open at the last event — counted busy to there
```

**The bootstrap is separated and that is the whole point.** No run can evaluate before its first
build finishes, so that stretch is not a starved lane — and folding it into one percentage is how
the same question got two wrong answers on this box before this block existed. `dead` is a share of
the span **since the first evaluation began**, never of the whole run. An evaluation interval is one
node LIFECYCLE — `(node_id, generation)` — so a node reset and re-evaluated counts busy twice rather
than having its second evaluation reported as dead time (fixed 2026-09-22).

Measured across the two runs here, same engine and the same `eval_parallel: 2`:

| run | bootstrap | span after it | dead | windows |
|---|---|---|---|---|
| `e5small-dr-unified-v9` | 1.09 h | 23.66 h | **6.61 h (28%)** | 1.41 h, then 5.20 h |
| `e5small-dr-unified-v10` | 1.50 h | 2.82 h | 0.00 h (0%) | — |

Opposite outcomes that a single all-run percentage could not tell apart. The **windows are named**
rather than only totalled, because `12.28h → 13.69h` is what makes a starvation window findable — a
total only says one happened. Overlapping evaluations merge into one busy stretch, so a two-lane run
cannot report the same idle time twice, and an evaluation still open at the last event is counted
busy to there: true of a live run, and the most a killed one can prove.

## `parser-stats`

Read-only. How the structured-output parser really behaved on **your** endpoints.

`parse_structured` walks a fallback order (`tool_call` → `baml`) and returns a validated object
whichever parser answered — so a native function-call collapse that a second provider call rescued
used to leave no trace at all. This reads the `structured_parse` observations from `spans.jsonl`
and tallies them per phase.

```bash
looplab parser-stats RUN_DIR [--json]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory (reads its `spans.jsonl`) |
| `--json` | off | Emit the tally as JSON for a scripted caller |

```
runs/demo: structured-output parser, per phase
  propose                asks   214   first-try  97.7%   repaired   1.4%   failed    0   won: tool_call=214
  implement              asks   631   first-try  84.6%   repaired  11.2%   failed    3   won: baml=97, tool_call=531
```

* **first-try** is how often the FIRST parser in the order answered. This is the number
  `Settings.llm_parser` should be decided on, and it is per phase because a Researcher ask and a
  Developer ask hit different models — one run-wide average is not actionable.
* **repaired** counts wins that only validated after schema-aligned coercion. A `tool_call` that
  needed repair is a native call that nearly collapsed; it is deliberately not counted as a clean
  first-try win, because that would hide exactly the signal the setting turns on.
* **failed** is the whole walk failing — every parser in the order exhausted, or the walk stopped
  at a TRANSPORT failure no second parser could fix (the endpoint unreachable, throttled,
  overloaded or refusing the key, or the ask cancelled). Those re-raise instead of re-asking
  through `baml`, because the client raises them only after its own retry ladder ran out, and
  re-asking bought that whole ladder a second time.

Exit 2 when the run has no such observations: a run recorded before 2026-08-19, or one where
nothing was traced. It says so rather than printing zeros, because "no data" and "the parser never
failed" are opposite conclusions.

---

## `stage-dups`

Read-only. Answers two questions about a run's staged evals that nothing else can, and keeps them
apart on purpose because on the corpus that motivated this they **disagreed**.

```bash
looplab stage-dups RUN_DIR
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory (reads its `events.jsonl` only — no fold of anything but `stage_finished`) |

The shape of the output (illustrative — the numbers are whatever the run recorded):

```
stage rows: 67  completed: 41  with an input key: 12
  unkeyed: opaque_entry=29

identical outputs (observed, not predicted):
  mine: 5 stages produced the same bytes (nodes 3, 9, 10, 11, 14) — 2.56 h after the first
  total duplicated: 2.56 h

cross-node reuse key: 1 candidate hit(s), 0 of them WRONG, 0.64 h
  a wrong hit is a stale artifact silently feeding the next stage — the number that decides
  whether a cache may ship, not the hours.
```

* **Identical outputs** is an *observed* fact: two completed stages recorded the same
  `(path, sha256)` set on their `stage_finished` rows, so they really did produce the same bytes. The
  first one is work that had to happen; every later one is duplication, priced at its own recorded
  seconds.
* **Cross-node reuse key** replays `stage_input_key` first-wins, exactly as a cache would, and then
  checks the answer against what each stage actually produced. **`WRONG` is the number that
  matters.** It is printed even when it is zero, because "no wrong hits over 12 candidates" and "no
  candidates" are different states with the same headline.

**Why the two are separate.** The request that produced this command proposed keying reuse on each
node's *declared* mining parameters. Replayed over the real runs that key makes 7 hits and **4 of
them are wrong**: `rubertlite-dr-unified-v8` nodes 3, 4 and 8 all declare
`{mining_type: 1, n_negatives: 2}` and mined three different negative sets, while nodes 5, 6, 9 and
14 declare no mining parameters at all and mine anyway. A declaration the candidate authored is not
evidence about what its code computed (see `docs/36-agent-driven-decisions-2026-08-13.md`), so the
duplication report is keyed on produced BYTES and the reuse report on inputs the engine reads for
itself — and this command prints both rather than letting one stand in for the other.

**A row written before 2026-08-17 carries neither field** and is counted as *unkeyed*, not as
evidence either way; a run from before that date reports `unrecorded=N` and no duplication.

---

## `edit-types`

Read-only, no model. What KIND of edit each experiment made, which kinds paid, and how much of what
this run "added" it had already deleted once.

```bash
looplab edit-types RUN_DIR
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory (folds its `events.jsonl`; reads the committed `files` of each node and its FIRST parent) |

The classification is deterministic — one regex pass per changed line, no model — over the closed
vocabulary `looplab/tools/node_diff.py::EDIT_TYPES`: `comment`, `import`, `definition`,
`control_flow`, `hyperparameter`, `data_io`, `logging`, `call_argument`, `whitespace`, `other`. A
line is asked those questions in that order and takes the first that answers yes, so
`print(f"loss={loss}")` is `logging` rather than `call_argument` and `lr = 3e-4  # tuned` is a
hyperparameter edit rather than a comment.

The shape of the output (illustrative):

```
edit types over 12 parent->child pair(s), 11 with both metrics (direction=min)
type              +lines  -lines  pairs  improved    mean gain
import                14       2      6       2/6   +0.0004120
hyperparameter        41      33     10      6/10   +0.0031400
data_io               12       9      4       1/4   -0.0002210
control_flow          27      15      7       3/7   +0.0009900
  a pair is counted under EVERY type its diff touches; the gain is the pair's, not the type's share
  of it — this ranks kinds, it does not attribute a metric to one.

re-introduced lines: 34 of 118 substantive added lines (29%) had already been deleted earlier in the
same lineage
  node 9: 12/31 (39%), lineage depth 5
      train.py: scheduler = "cosine"  (deleted at node 4 -> node 6)
```

**Why this exists.** EvoTrace classified committed edits across 121 agent runs and found the gains
concentrated in three of nine types, while ~30 % of ADDED lines were lines the same lineage had
already deleted — a share that ROSE over the run in 118 of the 121. LoopLab shipped the diff
(`diff_nodes`) and neither fact, so nothing could tell a run that is exploring from one that is
cycling. The same classification is a section of the agent-facing tool
(`diff_nodes(section="edits")`), so the agent that is about to re-propose a deletion is told before
it does.

**What it will not do.** A pair whose file set is missing from the record is NOT classified and is
counted separately — an unreadable record is not a pair that changed nothing. The lineage is the
FIRST-parent chain: a line deleted in a sibling's branch is not this node's history.

---

## `proxy-accuracy`

Read-only, no model. Was the proxy that KILLED candidates in this run any good?

```bash
looplab proxy-accuracy RUN_DIR
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory (folds its `events.jsonl`; reads `proxy_scored` against the metrics that came back) |

`search/proxy.py::pairwise_accuracy` counts, over every pair of scored-and-evaluated nodes whose
realized metrics differ, how often the proxy ordered them the way the evaluation later did — the
measure the field quotes its own pre-execution judges in (predict-before-execute reports 61.5 %
pairwise; Rehearse measured its judge decaying 82.8 → 56.9 % late in a loop *while remaining willing
to decide*). A pair the proxy scored EQUAL is reported separately: that is no ordering, not a wrong
one.

```
proxy scored 14 candidate(s); 11 of them were evaluated and can be checked; 3 were KILLED
(`proxy_skipped`), 2 node(s) carry no proxy score
pairwise accuracy: 63.6% (35 of 55 ordered pairs)
  measured over the candidates the proxy LET THROUGH: a killed node has no metric, so the kill's
  own error rate is not in this number.
```

**The number is biased optimistic, and the report says so.** A killed node has no realized metric —
that is what killing means — so it can never enter a pair, and what is measured is the ordering
among the candidates the proxy already approved. The only counterfactual a run can hold is a killed
node that was evaluated anyway (a re-run, an injection), and the report counts those separately.

`proxy_kill_fraction=0` (the default) turns the kill off and keeps the score as an audit signal;
this command is what that decision should be made on.

---

## `seed-distance`

Read-only, no model. How far each experiment moved from the **seed program** it descends from, and
how much of that movement is tuning rather than structure.

```bash
looplab seed-distance RUN_DIR
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory (folds its `events.jsonl`; reads the committed `files` of each node and of its lineage ROOT) |

The sibling of [`edit-types`](#edit-types) and deliberately not the same question. `edit-types`
measures each parent→child **step**; this measures the whole walk, in **one** diff against the
first-parent lineage root — so a change and its undo **cancel**, where a per-step tally counts two
edits. Same classifier, same closed vocabulary (`looplab/tools/node_diff.py::EDIT_TYPES`), no second
taxonomy; `looplab/search/seed_distance.py` only groups it into three bands plus the vocabulary's own
residue, and that partition is asserted total at import:

| Band | Types | Why |
|---|---|---|
| tuning | `hyperparameter`, `call_argument` | the knobs — the same knob written as a literal or as a keyword argument (`Adam(..., lr=1e-4)`) |
| structural | `import`, `definition`, `control_flow`, `data_io` | what the program **is**: its dependencies, shape, path and where its data comes from |
| cosmetic | `comment`, `whitespace`, `logging` | what a reader sees and the machine does not — excluded from every share's denominator |
| *(residue)* | `other` | counted in the total, claimed by no band |

```
distance from the seed program over 2 descendant node(s) (1 seed(s) are their own reference; direction=min)
 node  seed  depth  files  lines  tuning  struct  cosmetic  tuning%  re-added        gain
    1     0      1      1      2       2       0         0     100%         0        +0.1
    2     0      2      1      7       4       2         1      67%         0        +0.2
  lines = added + removed against the SEED, so a change and its undo cancel; `re-added` is what this node's own lineage had already deleted.
  tuning share of the movement, improved (2 node(s)): 83%; not improved: n/a
  MLGym reports that models usually improve by finding better hyperparameters. 2 node(s) is an observation about this run, not a test of that.
```

`gain` is direction-aware and measured against the node's **own seed**, so the last two lines are the
shape MLGym's sentence is in: the mean tuning share of the nodes that beat their seed, beside those
that did not. The count is printed with it on purpose — a dozen nodes is an observation about one
run, not a test of a field result.

**The path is not thrown away with the displacement.** `re-added` is
`node_diff.py::reintroduced_lines` on the same first-parent chain: lines this node adds that its own
ancestry had already deleted. A lineage cycling in place therefore reads as re-introductions rather
than as a node that never moved.

**What it will not do.** It decides nothing — no selection, gate or proposal cue reads it, and doc 17
§11's own warning ("novel ≠ good") is why: a distance *maximised* is a run rewarded for churn. A node
whose file set is missing from the record is NOT measured and is counted separately, because an
unreadable record is not a node that never moved. And this is the distance from the seed **program**;
the semantic distance from a seed **corpus** (§11/§17's Scoop-Check, an embedder over a versioned
external corpus) is a different, unbuilt artifact.

---

## `workspace-bytes`

Read-only, no model. What this run's node workspaces actually **weigh**, beside the only sentence
its own log ever made about them.

```bash
looplab workspace-bytes RUN_DIR [--max-entries 200000] [--node 4] [--top 3]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory (walks its `nodes/*` workspaces; reads its own `workspace_seeded` rows for the claim column) |
| `--max-entries` | `200000` | The BOUND, in directory entries stat'ed across the whole run. Spent = the walk stops and every total becomes a floor |
| `--node` | *(all)* | Spend the whole budget on ONE node (its id, or its directory name) |
| `--top` | `3` | How many of a node's largest subtrees to name |

**Why it exists.** `workspace_seeded` is the only workspace fact in the event log, and it says
`.[auto]:75 tracked` — an accurate statement about 0.9 MB, and the sole thing a reader could see
about a directory that measured **944,779,776 B**, 937,847,296 of it three intermediate checkpoints
plus a final because that node's own trainer said `save_total_limit=3`. So the one visible number
named the copy, the copy got blamed for 727 GB it never wrote, and a whole migration proposal was
written against a mechanism responsible for 0.096 % of the bytes
(doc 37 §6 — the measurement that DECLINED it — and §8's R1, which asked for
exactly this receipt). The claim and the measurement now print on the same rows. Since 2026-09-23
the row also records `workspace_bytes`, the bytes the seed copied from the editable tree(s) — the
workspace AS SEEDED, so a run whose node directories are gone still says how big each seed was;
what the node's own run wrote afterwards is still only this walk's to measure.

```
workspace bytes for runs/demo — apparent size (sum of file sizes, what doc 37 quotes), symlinks NOT followed
entry budget: 1,204 of 200,000 directory entries spent; the walk COMPLETED

where                                  bytes     files
(the record)                       1,204,913         5
nodes/                           944,779,776       168
confirm/                                   0         0
run total                        945,984,689       173
  run total = 945,984,689 B (902.2 MiB). `(the record)` is the run directory's own top-level files: the event log, the snapshots, the lock.

node workspaces, largest first (top 3 subtree(s) each):
  node_4: 944,779,776 B (901.0 MiB) in 168 file(s)
      checkpoint-1200/            312,615,765 B (298.1 MiB)  in 6 file(s)
      checkpoint-800/             312,615,765 B (298.1 MiB)  in 6 file(s)
      final/                      312,615,766 B (298.1 MiB)  in 6 file(s)
      seeded (the log's only workspace fact): .[auto]:75 tracked, data:train->link
```

**The bound is stated, and crossing it is a floor rather than a smaller number.** A byte total over
a tree is unbounded work — doc 37 §9 records that as R1's own open problem — so the walk spends one
shared budget of directory entries. When it runs out the walk **stops**: every total prints with
`>=`, the nodes and subtrees it never reached are named `NOT WALKED` (which is not the same claim as
`0 B`), and the report ends with the call that continues past it, at a budget the caller has not
already spent.

```
BUDGET SPENT after 200,000 entries: every number above is a FLOOR (>=), not a measurement.
  continue:  looplab workspace-bytes runs/demo --max-entries 400000
  or spend the whole budget on one node:  looplab workspace-bytes runs/demo --node <id>
```

**What the number is.** The **apparent** size — the sum of file sizes — not allocated blocks, so it
is directly comparable with doc 37's figures and reads differently from `du` (which counts blocks:
larger for many small files, smaller for a sparse one). **Symlinks are never followed**: a `data:`
mount is a link into a dataset the node did not write (189 GiB on the v1 testbed), so it is counted
as the link it is and its target is not walked — which is also what keeps the walk inside the run
directory it claims to be measuring.

**What it will not do.** It decides nothing and deletes nothing. Doc 37 §8's next two rungs — a
workspace disk budget stated to the Developer (R2), and reclaiming non-champion checkpoints at run
end (R3) — both need something this command deliberately is not: R3 deletes evidence
`engine/metric_salvage.py` reads, and needs a written retention policy first.

---

## `belief-key-split`

Read-only, no model, **over a runs root**. Where the seed-TEXT belief key and a CONCEPT key would
disagree — and what a concept key would merge.

```bash
looplab belief-key-split RUNS_ROOT [--limit 20] [--json]
```

| Option | Default | Description |
|---|---|---|
| `RUNS_ROOT` | `runs` | The runs root (runs found at any depth, the walk stopping at a run), or a single run directory. One `fold` per run |
| `--limit` | `20` | How many split groups to print, widest first |
| `--json` | off | Emit the whole report as JSON |

`card_ledger.py::_apply_card_belief_lineage` keys belief identity on the seed TEXT
(`hypothesis_statement_digest(seed)`); the sibling design proposes {concepts} + metric + direction
instead. This groups tagged cards by **(run, concept set, direction)** and lists the groups the text
key SPLITS, with the statements, evidence and verdicts a concepts-keyed merge would pool:

```
84 concept-equal group(s) over 691 card(s) in 7 run(s) — 528 tagged, 163 untagged, 0 with no seed statement (excluded)
distinct belief ids per group: 1x66 2x9 3x2 4x3 5x3 7x1
18 group(s) SPLIT by the seed-TEXT key, covering 61 card(s); 5 of them would pool CONFLICTING verdicts
```

*(the shape of the report; the numbers above are the 2026-08-26 hand fold this command replaces, not
this command's own output.)*

**It changes no key and calls no group a restatement.** Disagreement is not evidence that the
concept key is right: an identical concept set does not establish an identical belief —
"temperature 0.05" and "temperature 0.01" are two positions on one axis — so a merge POOLS two
experiments' evidence under one verdict, which is worse than today's fragmentation. Groups whose
members' verdicts already differ are flagged `CONFLICTING VERDICTS` because those are the ones a
human must read first. Reading them is the decision; this is the corpus.

**Two stated scope limits.** The key is (run, concept set, direction) and not (concepts, metric,
direction): within one run the objective is constant, so the metric changes no group here, and
merging ACROSS runs is a bigger claim this instrument does not make. Runs are identified by
`core/run_identity.py::run_ref`, so two incarnations of one directory name stay two runs. A card
with no concept tags, or with no seed statement (hence no `belief_id`), is counted and EXCLUDED —
neither can agree or disagree.

---

## `card-ladder`

Read-only, no model, **over a runs root**. The direction → experiment ladder, and the one trigger
the unbuilt UNDERCUT rule is waiting on.

```bash
looplab card-ladder RUNS_ROOT [--limit 20] [--json]
```

| Option | Default | Description |
|---|---|---|
| `RUNS_ROOT` | `runs` | The runs root, or a single run directory. One `fold` per run |
| `--limit` | `20` | How many trigger rows / runs to list |
| `--json` | off | Emit the whole report as JSON |

Three of the four card propagation rules already hold by construction (support does not flow up,
refutation does not flow up, a broad claim gets a child TALLY rather than a verdict). Rule 3 —
refutation flows DOWN as **undercut** — was deferred against a measurement, and its trigger was
written down: *build it when a fold produces a card with BOTH `child_card_ids` and a non-empty
`evidence`*. This evaluates that sentence:

```
691 card(s) over 7 run(s); 1 parent/child edge(s); max depth 1
ladder depth histogram: 0x690 1x1
1 card(s) with children, of which 1 carry NO own-level evidence

TRIGGER NOT FIRED — no card in this corpus carries both `child_card_ids` and a non-empty `evidence`,
so the undercut rule would have zero possible firings.
```

*(the shape; the counts are the 2026-08-26 fold this command replaces.)*

Both halves of the predicate are load-bearing: a card with children and no own evidence is a
research direction nobody ran an experiment against at its own generality (nothing to refute), and a
card with evidence and no children has nobody to undercut. Only the conjunction is the state rule 3
acts from. FIRED means the corpus can now reach that state — never that the rule should be written
a particular way, which stays the operator's decision.

---

## `fidelity-agreement`

Read-only, no model, **over a runs root**. Does the CHEAP evaluation level rank candidates the way
the FULL one does? (doc 68 68.5, `events/fidelity_agreement.py`)

```bash
looplab fidelity-agreement RUNS_ROOT [--limit 20] [--json]
```

| Option | Default | Description |
|---|---|---|
| `RUNS_ROOT` | `runs` | The runs root, or a single run directory |
| `--limit` | `20` | How many runs to list |
| `--json` | off | Emit the whole report as JSON, with each run's nodes |

The search scores on a cheap profile, and the cascade trusts that ordering to decide what survives.
The only place a run records both levels for one node is the confirm phase, which re-evaluates the
top-K by the search number at `full` (`confirm_top_k` >= 2 with `confirm_seeds` >= 1 records pairs;
both default to 0). This reads each confirmed node's search number beside its confirmation mean. It
reports pairwise ordering agreement per run and pooled across runs (each pair lies inside one run),
and Spearman's rho over average ranks when a run has three or more such nodes on one ruler. A tie on
either side is no ordering: it is counted apart, never as a disagreement.

A number's LEVEL is the protocol it was measured under, as its record says: the search number's
`metric_provenance.comparability.protocol.profile`, and the digest every counted confirm seed ran on
(`node_confirmed.protocol_profile`). Never the profile's name: a node that leaves `eval_profile` null
is scored at the Strategist's fidelity, which the rule Strategist sets to `full` in the endgame, and
on a task that declares no profiles `smoke` and `full` are both the base command. A node measured on
one ruler at both measures seed noise, not fidelity, and is counted apart; one with no record on a
side (every log before the records, every task with no profiles) is `unknown`; and pairs form only
among nodes sharing one (search ruler, confirm ruler) pair.

Two limits the report states with every reading: confirmation takes the top-K by the search number,
so this is the ordering of the candidates the search PROMOTED, never of those it pruned; and the
comparison crosses seed sets (the search at seed 0, confirm from `confirm_seed_base`, 1 by default),
so a disagreement is fidelity OR noise. An operator-forced confirmation writes no `node_confirmed`
and is not read. Only nodes whose number counts toward the best are read. A run whose event log is
damaged part-way is SKIPPED, by every corpus instrument, with the store's own `[INCOMPLETE RECORD]`
sentence on stderr: its prefix is not the run. With no ordered pair anywhere it
says `NO ORDERED PAIR` rather than printing an agreement. It arms nothing, and doc 52's
`smoke-full-rank-fidelity-unmeasured` is the box measurement it exists for.

---

## `asha-rungs`

Read-only, no model, **over a runs root**. Did any run publish a rung CURVE the ASHA watchdog could
have halved?

```bash
looplab asha-rungs RUNS_ROOT [--limit 20] [--json]
```

| Option | Default | Description |
|---|---|---|
| `RUNS_ROOT` | `runs` | The runs root, or a single run directory |
| `--limit` | `20` | How many runs to list |
| `--json` | off | Emit the whole report as JSON |

Successive halving needs a sequence of intermediate objective observations at increasing training
plus siblings at the same rung to rank against. Two rungs are reported separately, in the
watchdog's own order:

| Rung | Read from | What it decides |
|---|---|---|
| contract | the `inert_reason` + `kill_reachable=false` `asha_monitor` span `engine/asha_monitor.py::_state_asha_inert` writes | whether a kill was reachable AT ALL for that metric contract — decided before the first tick |
| observational | distinct `resource` coordinates on `asha_monitor` spans and `asha_rank` rows | whether the training ever printed the objective more than once (`CURVE_MIN_POINTS` = 2), and how many nodes share one coordinate |

The launch snapshot's `asha_live` / `asha_live_kill` / `asha_live_min_siblings` are printed beside
each run, because the contradiction this is pointed at is a config that says underperformers are
being stopped over a corpus where the kill could never fire.

**Its silence is bounded, and the report says so.** The samples it can see are the ones the watchdog
PUBLISHED — an `asha_monitor` span opens on a verdict CHANGE or to announce inertness, and
`asha_rank` rows are appended only on a warning/recovery edge — so an empty reading is consistent
with "the curve existed and never changed the verdict" as well as with "there was no curve". An
`inert_reason` is the strong evidence: the engine said the kill was unreachable before it read any
log. A run with no readable `spans.jsonl` is reported UNREADABLE, never as a run without a curve.
It arms nothing: `Settings.asha_live_kill`, the min-siblings floor and the undeclared
`eval.metric.resource_key` are all exactly where they were.

---

## `export-sft`

Read-only, no model. This run's model turns as **execution-grounded** SFT rows.

```bash
looplab export-sft RUN_DIR [--out sft.jsonl] [--only-successful] [--op implement]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory (reads its `spans.jsonl` and folds its `events.jsonl` for the outcomes) |
| `--out` | `<run>/sft.jsonl` | Where to write the corpus |
| `--only-successful` | off | Keep only turns whose node produced a usable metric AND stayed feasible |
| `--op` | *(all)* | Keep only one operation (`propose`, `implement`, …) |

One JSONL row per answered generation span:

```json
{"messages": [...], "completion": "...", "op": "implement", "model": "...", "phase": "build",
 "run_id": "...", "task_id": "...", "direction": "min",
 "outcome": {"node_id": 7, "metric": 0.2249, "status": "evaluated", "feasible": true, "error_reason": ""}}
```

**Why the outcome rides with every row.** Frontis-MA1 (39.39 → 60.61 %) and SandMLE (+20–67 %
relative) train operators from exactly this corpus, and what makes it worth anything is the
grounding: a turn is a training example only in company with what the node it belongs to actually
produced. Without it, a corpus teaches an operator to sound like this run rather than to succeed
at it.

**What it refuses to pretend.** A generation with an input and no answer — a budget cut, a transport
failure, a refusal — is not a row and is counted separately, because a corpus that keeps those
teaches an operator to answer nothing. A turn whose input chain could not be reconstructed carries
`input_partial: true` (the same stamp `traceview.hydrate_inputs` sets), so a short retained
projection is never presented as a complete prompt. A run with tracing off exits 2 rather than
writing an empty file.

The text is the run's own trace projection: capture-time redaction and projection caps already
applied. This copies that record; it re-reads no prompt from anywhere.

---

## `concept-coverage`

PART IV D5 (§21.11) read-only diagnostic. Folds a run's event log and tags each experiment with the
research **concepts** it touches over a concept **axis-DAG** (multi-label — one experiment can touch
`loss/decoupled-contrastive` *and* `regularization/r-drop`), then reports per-axis coverage, the dominant
concept / axis-clique **concentration**, and the standing **uncovered-region alarm** — the regions the
search footprint never entered (e.g. *"0 coverage in {negatives/external-mining, distillation/teacher-distill,
data/synthetic-queries} across all N experiments — direct the next proposals there (not just 'broaden')"*),
which fires from the first node rather than waiting for narrowing to accumulate. The default is read-only
and never touches selection. The explicit `--persist` exception retro-tags only a fully finalized,
non-running run; it owns `engine.lock`, revalidates the terminal protocol, and CASes the exact event-log
snapshot it analyzed. A run that is stopped, finalizing, resume-pending, still holding `engine.lock`, or
changed during analysis is rejected rather than receiving stale tags.

**Agentic by default** (agentic-first concept): the LLM builds the map — it grows the concept vocabulary
from the actual experiments (reading each node's code/logs), so **it sends node code/logs to the configured
LLM endpoint by default**. Pass `--offline` for the fully local, no-network deterministic heuristic (coarser:
needs a curated `--task-type` pack and cannot derive per-task importance). Four other Part IV diagnostics
below (`lock-in`, `board-dedup`, `research-targets`, `novelty-recall`) share this `--offline` opt-out
contract. `lesson-guard` is LLM-only and has no offline verdict path. `asset-brief` is the other exception:
it stays offline-by-default (`--llm` opt-in) because its agentic path is a heavier full tool-loop.

```bash
looplab concept-coverage RUN_DIR [--task-type dense-retrieval] [--offline] [--model ID] [--repo PATH]
                         [--jobs N] [--persist]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory to fold and diagnose |
| `--task-type NAME` | inferred from the run's `task_id`, then from its GOAL | Concept pack to SEED the agent's build (e.g. `dense-retrieval`); the LLM verifies/expands it, or builds from scratch when no pack matches. Since 2026-09-08 an id that names no pack (every run answers `repo_task` or a run name) falls back to the run's own goal, which selects a pack only when it names ≥2 distinct concepts of that pack's DOMAIN axes — so a goal naming only a batch size and a learning rate still selects nothing |
| `--offline` | off (**default is the agentic build**) | Skip the LLM/network and use only the deterministic alias heuristic over the curated seed pack — a fast local fallback (needs a pack; no per-task importance) |
| `--model ID` | configured model | Override the model for the agentic build |
| `-j, --jobs N` | `8` | Concurrent node-tagging calls in the agentic build |
| `--persist` | off | Append generation-fenced memberships to an exact, fully finalized finished snapshot. Repeated same-source results are idempotent. Agentic/LLM results carry reviewed `classifier` provenance, become visible to replay-derived indexes, and can upgrade identical earlier heuristic ids; the command does **not** rebuild a capsule already emitted during finalization. Exact `--offline` results carry `offline-heuristic` provenance and remain display-only. Operator edits and existing classifier evidence cannot be downgraded. There is no live-run override. |
| `--repo PATH` | — | Task repo to ground the per-task uncovered-region derivation with a D1 prior-art brief |

---

## `asset-brief`

PART IV D1 (§21.2) offline diagnostic. Produces the seed-time **prior-art & available-assets brief** for
a task repo — the on-disk result tables, sibling checkpoints (metrics carried in their filenames), and
reusable trainer capabilities a fresh proposer would otherwise miss. The primary path (`--llm`) is an
**agent** that explores the repo with read-only tools and writes a grounded brief; the default is a
bounded, task-agnostic heuristic scan (its domain vocabulary is a pluggable per-task-type pack, opted in
via `--task-type`). Read-only — nothing is executed or written.

```bash
looplab asset-brief REPO [--task-type dense-retrieval] [--llm] [--model ID]
```

| Option | Default | Description |
|---|---|---|
| `REPO` | *(required)* | Task repo to sweep for prior art & on-disk assets |
| `--task-type NAME` | generic | Task family whose capability vocabulary to apply (e.g. `dense-retrieval`); omit for a purely generic scan |
| `--llm` | off (offline scan) | Use the **agentic** brief (an LLM explores the repo with read-only tools) instead of the heuristic scan. Needs a reachable endpoint |
| `--model ID` | configured model | Override the model for `--llm` |

---

## `lock-in`

PART IV D7 (§21.8) read-only analytic. Over the concept graph, finds the longest run of **consecutive**
experiments confined to one axis-region — the "same-lever streak" the flat coverage signal was blind to
(on the `rubertlite` replay it trips at ~node 29) — and fires when it exceeds the threshold. Read-only,
deterministic once the concept tags exist. The LLM builds those tags by default; `--offline` uses the
coarser deterministic tagger.

```bash
looplab lock-in RUN_DIR [--task-type NAME] [--threshold 5] [--offline] [--model ID]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory to fold and diagnose |
| `--task-type NAME` | inferred from `task_id`, then from the run’s GOAL | Concept-graph skeleton (e.g. `dense-retrieval`). Since 2026-09-08 an id that names no curated pack falls back to the run’s own goal, which selects one only when the goal names ≥2 distinct concepts of that pack’s domain axes |
| `--threshold N` | `5` | Consecutive same-lever experiments that trip the alarm |
| `--offline` | off | Do not call the LLM; build tags with the deterministic heuristic |
| `--model ID` | configured model | Override the model used for the agentic tag build |

---

## `board-dedup`

PART IV D4 (§21.5) read-only analytic. Tags canonical Card work items (several may share one `belief_id`) and surfaces the dominant **within-concept**
redundancy (merge aggressively — e.g. the DCL cluster) plus **cross-branch** look-alike pairs a blind
lexical/vector merge would wrongly collapse (keep distinct). The LLM builds/tags the graph by default;
`--offline` forces the deterministic heuristic. Read-only; merges nothing.

```bash
looplab board-dedup RUN_DIR [--task-type NAME] [--offline] [--model ID]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory whose Card belief board to analyze |
| `--task-type NAME` | inferred from `task_id`, then from the run’s GOAL | Concept-graph skeleton (an id naming no curated pack falls back to the goal — see `concept-coverage`) |
| `--offline` | off | Do not call the LLM; use deterministic graph and hypothesis tags |
| `--model ID` | configured model | Override the model used for the agentic build/tag pass |

---

## `research-targets`

PART IV D2 (§21.3) read-only analytic. Turns the coverage map into a ranked set of axis-structured
deep-research targets: **uncovered** axes first (the blind regions), **failed directions** re-framed as
"research a different implementation" (so the loop stops re-proposing the failed variant), then
**under-covered** axes. The agentic path also derives task-specific important-but-uncovered directions;
`--offline` emits only deterministic axis targets. Read-only; produces the targets, runs no research.

```bash
looplab research-targets RUN_DIR [--task-type NAME] [--asset-repo PATH] [--offline] [--model ID]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory whose coverage to target |
| `--task-type NAME` | inferred from `task_id`, then from the run’s GOAL | Concept-graph skeleton (an id naming no curated pack falls back to the goal — see `concept-coverage`) |
| `--asset-repo PATH` | — | Task repo used to ground the derived importance and queries in a D1 asset brief |
| `--offline` | off | Do not call the LLM; use the deterministic graph and axis targets only |
| `--model ID` | configured model | Override the model used for the agentic build |

---

## `novelty-recall`

PART IV E3 (§21.12) read-only novelty-gate audit. It clusters near-duplicate ideas among experiments
that were actually built, then — by default — asks the configured LLM to distinguish a true paraphrase
from a legitimate variant. `--max-pairs` bounds the paid adjudication calls and the command sends at most
the two truncated idea texts for each selected pair. `--offline` reports unjudged candidate pairs without
calling an endpoint.

The displayed recall is explicitly an **optimistic diagnostic**, not a calibrated quality metric: its
numerator counts gate-rejection events while its denominator adds adjudicated leaked pairs, and only the
most-similar bounded tail is judged. Treat the leaked-pair list as the actionable output.

```bash
looplab novelty-recall RUN_DIR [--offline] [--max-pairs 60] [--model ID]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run whose executed proposals should be audited |
| `--offline` | off | Skip LLM adjudication and return candidate near-duplicate pairs only |
| `--max-pairs N` | `60` | Maximum most-similar pairs to adjudicate (`0..100000`; one LLM call per attempted pair) |
| `--model ID` | configured model | Override the adjudication model |

---

## `lesson-guard`

PART IV D6/E4 (§21.7/§21.12) read-only, LLM-backed audit of the run's distilled lessons. It checks
whether a lesson generalized one failed implementation into a rejection of an otherwise sound direction,
then scans up to 40 lesson pairs for contradiction. It writes no events and never changes selection or the
lesson store. This command has no offline verdict path: an unreachable or fully abstaining verifier is
reported as **inconclusive**, not as a clean result.

```bash
looplab lesson-guard RUN_DIR [--model ID]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run whose distilled lessons should be audited |
| `--model ID` | configured model | Override the verifier model |

---

## `concept-authorship`

PART IV D5, the READ side. The classifier cadence REPLACES a node's concept membership rather than
merging into it, so once it has run, what the PROPOSER said the node was about is invisible to every
read surface (`events/digest.py::_folded_axes` forbids resurrecting the frozen `idea.concepts`, and
rightly: a deliberately cleared node must not keep classifying under its old authored axis). The fold
therefore keeps the authored set beside the membership in `RunState.node_concepts_authored`, and this
is the instrument over it: per node the authored set, the folded set, what survived and what was
replaced, plus the run totals and a survival rate.

Pure projection — no model call, no write, nothing appended. Both sides are canonicalized through the
run's consolidation rename map first, so a concept a later merge RENAMED is not reported as a
classifier replacement. A run whose log predates the record reports zero authored nodes, which is the
honest reading of a log that never carried the claim.

```bash
looplab concept-authorship RUN_DIR [--limit 30] [--json]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run whose folded memberships to compare against their authoring |
| `--limit N` | `30` | How many node rows to print (the totals are always over the whole run) |
| `--json` | off | Emit the whole report as JSON |

---

## `cross-run-index`

PART IV cross-run Step 1 (§21.20.3). Builds a **lean diagnostic** index: a versioned run passport plus
latest folded node rows with optional metric and best, from `<run_root>/*/events.jsonl` + task snapshots.
Rebuild ordering is content-deterministic even when copied runs share coarse keys. `--incremental` reuses a
source-digest cache and prints built/cached/skipped receipts for unusable run projections.

Portfolio scanning accepts only ordinary, non-symlink event logs and task snapshots. Event logs are hashed
as a stream; `task.snapshot.json` is capped at 4 MiB before JSON materialization. An oversized/non-regular
snapshot or event log is excluded with a bounded skip reason that never reflects a source path or damaged
content. The disposable incremental cache is likewise rejected and rebuilt before parsing when it exceeds
256 MiB or is not a regular file.

This is still not the full CR0 corpus-health/per-generation measurement index: reset generations collapse
to the latest folded attempt, duplicate run identities are not deduplicated, and a missing/garbled task
snapshot degrades its kind/metric fields to empty without a dedicated receipt. The default non-incremental
CLI returns only the index and therefore discards the incremental builder's skip receipts. No LLM/endpoint
and no new source of truth.

```bash
looplab cross-run-index RUN_ROOT [--incremental] [--json]
```

| Option | Default | Description |
|---|---|---|
| `RUN_ROOT` | *(required)* | Directory holding run subdirs (each with `events.jsonl` + `task.snapshot.json`) |
| `--incremental` | off | Reuse `<run_root>/.cross_run_index.json`; print built/cached/skipped receipts and save the refreshed cache when the index is non-empty |
| `--json` | off | Emit the lean index array as JSON (receipts are not included in this JSON payload) |

---

## `cross-run-concepts`

PART IV cross-run Step 3 (§21.20). A portfolio overview over **valid concept capsules present in `MEMORY_DIR`**
from finalized opt-in runs: which raw concept slugs appear and in which recorded runs, each with its own
metric-bearing outcome. Each new capsule has bounded-source completeness triplets for concepts and outcomes,
plus an active-classifier-node producer receipt. Retained labels from a partial classifier row remain visible,
but the capsule, overview, run card, graph and digest stay partial; aborted/tombstoned nodes are excluded and a
partial-only run persists as an empty lower-bound capsule rather than disappearing;
the text command warns when known items were omitted, and `--json` exposes aggregate plus per-run source
receipts. The aggregate overview is also independently capped at 512 concept rows: its exact `n_concepts` /
`concepts_omitted` receipt is present in JSON and text mode explicitly reports a non-zero projection omission.
Legacy v2 capsules without collection or producer fields remain positive observations but have unknown totals and do
not contribute their potentially post-truncation rank signs. Malformed JSON, schema-invalid rows and duplicate
run identities are quarantined rather than returned; their read-health counts make `source_complete=false`, so
the text form cannot report an exact absence from a damaged capsule file. Missing, untagged or non-opt-in runs
remain outside this corpus, so capsule completeness is not whole-portfolio coverage. Raw metrics are deliberately **not** compared across tasks (different
task/direction ⇒ no shared contract), so a concept lists `run_id=metric` per run rather than a single
fabricated "best". Each concept also carries a **direction-normalized rank rollup** (`+better/~neutral/-worse`
half sign counts, with a within-run neutral band around the median): unlike raw metrics, a per-run "did this
concept land in the better or worse half of THIS run's own field, in THIS direction" rank IS comparable, so it
aggregates across runs into an advisory tendency (a relative rank, not causal profit, and never a selection
input). Pure read of `<memory_dir>/concept_capsules.jsonl` — no LLM/endpoint.

```bash
looplab cross-run-concepts MEMORY_DIR [--top 20] [--json]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir holding `concept_capsules.jsonl` (or the file itself) |
| `--top N` | `20` | How many most-explored concepts to list |
| `--json` | off | Emit the bounded overview, per-run cards, and capsule source-completeness/omission receipts as JSON |

---

## `evaluate-track`

**Runs a declared evaluation track over settled nodes' preserved workdirs** (doc 73 §1.4): the
@200 of nodes the search scored @20, drift weeks, any second ruler. The task declares it:

```json
"eval": {"tracks": {"at200": {"command": ["python", "score_service.py", "--beams", "200",
                                          "--ckpt", "{workdir}/out/final"],
                              "keys": ["InCart_FilteredUnseenRecall@200"], "timeout": 3600}}}
```

```bash
looplab evaluate-track runs/v12 at200                     # DRY RUN — prints each argv
looplab evaluate-track runs/v12 at200 --nodes 3,5 --apply # run and record
```

The command's LAST stdout JSON object holds the numbers (`keys` filters, `key_prefix` renames).
A node is measured only when it is evaluated in its current lifecycle AND its workdir — a real
directory, not a link — carries a `.looplab-manifest` stamp matching its code
(`eval_dispatch.py::produced_workdir`, the rule a parent's and a used artifact's workdir answer to):
a reset or rebuilt workdir is refused, never measured, before the command and again after it.
Results land beside the live metrics through the same row `import-metrics` writes
(`extra_metrics_imported`, `source: track <name>`, reconstructed key by key) — only the keys the node
does not carry yet, inside its 256-key map, and the report names a key it kept or could not fit; a
recorded key can be the objective (`metric_retarget`). `--apply` holds `engine.lock`; output goes to
`<run>/track_<name>.log`, written once the command exits with the `env_passthrough` values and every
known secret masked, as is the failure line printed here; a log that cannot be written leaves the
measurement recorded. The placeholders render ABSOLUTE paths, also for a relative `RUN`. An unreadable
run directory is a one-line refusal (exit 2), like a bad `--nodes`.
`--live` queues the same track for the run's RUNNING engine instead (a `track_requested` intent; no
stop, no `engine.lock`; at most 256 ids): it runs in a background worker on the run's own GPU pool — a
track declaring `gpus: N` leases N devices from it — and the main task records its numbers; a stopped
run keeps the request queued until it resumes (`engine/track_lane.py`). A search that ends with a
request queued serves it before it claims its finish; a stop, a pause or the spent wall clock cancels
the one running and keeps the queue for the next engine, with no receipt. The Assistant's
`evaluate_track` tool and the command API write the same intent.
The command runs from the node's workdir (`score_service.py` above is a file there); a track
declaring `env_passthrough` (credential NAMES read from the engine's environment) runs from the run
directory instead — decided by the declaration, not by which names this host holds — so it names the
node's files through `{workdir}`.

## `import-metrics`

**Imports metrics an operator measured after the run, beside each node's live ones.** The case it was
built for (2026-10-06): a run's nodes were scored at @20; a scoring service later re-scored their
checkpoints at @200, and the run was to be ranked by @200 (`metric_retarget`). `backfill-score-metrics`
could not carry those numbers — it recovers only what the run's own `score.log` printed, and only into
an EMPTY map.

```bash
looplab import-metrics runs/v11 at200.json --source "scoring service, 200 beams"          # DRY RUN
looplab import-metrics runs/v11 at200.json --source "scoring service, 200 beams" --apply  # write
looplab inspect runs/v11      # after a retarget: "N of M evaluated node(s) carry it; UNRANKED: …"
```

`at200.json` is `{"<node_id>": {"<metric>": value}}` (or the same under `"nodes"`). One folded
`extra_metrics_imported` row per node, bound to its current lifecycle, carrying only the keys the node
does not already have: a live value is never overwritten, so a second `--apply` writes nothing. The
values ride the `declared` channel with NO direction, and the reconstruction marker names each
imported key (`extra_metrics_backfill.keys`), so the UI labels exactly those keys `reconstructed`.
`--source` is required and kept on every row; `--precision N` records how coarse the values are.
`--apply` holds the run's `engine.lock` and refuses a live run. The node's map holds at most 256 keys:
the report counts only what the fold will keep and names any key past that bound
(`core/models.py::plan_extra_metrics_import`, the fold's own rule). An import is no live record for
`backfill-score-metrics`: a score-log backfill applied after it lands beside it, exactly as if it had
come first. An unreadable run directory or file is a one-line refusal (exit 2).

## `backfill-score-metrics`

**Recovers the objectives the score stage MEASURED and the record threw away.**

A vecsearch score stage computes a whole IR suite and **prints** it — Recall@k, nDCG@k, MAP@k,
MRR@k and Precision@k at seven cutoffs, 36 numbers — and the run keeps **one**. Dry run over
`runs/`: 28 of 29 scored nodes across five runs carry a recoverable block, **979 values** the
record had already computed and discarded.

Not a bug — an unused door. `auto` capture fires only when `metric.kind == "stdout_json"`, and
these tasks read their metric by `stdout_regex`, so it is structurally off; the `declared` channel
(`eval.metrics`) no task on disk has ever populated. Measured over every `*.jsonl` under `runs/`
(131 files, 15 run directories), the 400 records that *do* carry `extra_metrics` hold 1,600 values
across 4 keys — every one the engine's own CUDA-probe telemetry in the `specgate*` toys.

**What it buys, already.** `e5small-dr-unified-v4` node 3 scored 0.790898 against node 1's
0.764853, and nothing could say whether that was a recall@100 artifact. Its own `score.log`
answers: MAP@100 0.34 vs 0.29, nDCG@100 0.46 vs 0.41, MRR@100 0.41 vs 0.35 — it leads every
family, not one.

```bash
looplab backfill-score-metrics runs/                     # DRY RUN — prints every row it would write
looplab backfill-score-metrics runs/ --only my-run       # one run
looplab backfill-score-metrics runs/ --apply             # actually append
```

| Option | Default | Meaning |
|---|---|---|
| `RUN_ROOT` | *(required)* | The run root; every run under it |
| `--only NAME` | all | One run directory name |
| `--apply` | off | Actually append. Without it this is a dry run and writes nothing |

**What makes it safe to point at a real record**

* **Append-only, and a live record always wins.** One `score_metrics_backfilled` event per node;
  the fold applies it only where `extra_metrics` is empty, so a measurement taken while the run was
  happening can never be overwritten by a log read afterwards. The fold declines on exactly the
  condition the planner skips on, which makes a second pass idempotent **by construction**.
* **It never orients an axis.** No `extra_metrics_direction` is written, deliberately: nobody
  declared which way was better when those evals ran, orientation is a forward-looking declaration
  in `eval.metrics`, and asserting it retroactively would present a reconstruction as a
  measurement. The consequence is intended — the Pareto front declines to *rank* an axis it cannot
  orient, so these values are audit: readable everywhere, deciding nothing.
* **It reports precision per key.** These logs print the suite at 2 decimals and the primary at 6.
  v4 nodes 0 and 1 differ by 0.006 on the primary and are *identical* on every recovered metric —
  "equal on nDCG" and "the print statement cannot tell them apart" are different claims.
* **It names its own horizon.** `EventStore.read_all` stops at the first logical-sequence gap. On
  `rubertlite-dense-retrieval` that fence bites at event 20 of 1,624 lines, so a run with 81
  `node_created` rows folds to two nodes. The report says so rather than quietly reporting "1
  scored node".
* **It refuses a live run**, by the engine's own liveness rule on `engine.lock`: a `score.log`
  still being written describes nothing yet. With `--apply` it then HOLDS `engine.lock` until its
  last append, so no engine can start mid-pass and share the log with it; a lock it cannot verify
  (a link, a special file) or cannot hold counts as live.

## `repair-candidates`

**Which files this run's nodes had to fix, ranked by how many DISTINCT nodes fixed them.**

`RunState.repair_candidates()` has been derived on every fold since the repair ledger landed and had
no CLI, no route and no panel — the one question it answers, *what belongs in the source repo rather
than in one node?*, could only be asked from a Python REPL over the event log.

**DISTINCT NODES, not repair count**, and the distinction is the whole ranking: one node repairing
the same file four times is one discovery, while four nodes repairing it once each is a property of
the repo. A node inherits its PARENT's files and can never inherit a fix a SIBLING found — a node
becomes a parent only by winning on metric — so the same fix is paid for again on every branch.
Measured on `runs/e5small-dr-unified-v4`: **six** nodes repaired `looplab_stages.json` and **five**
repaired `vectorsearch/configs/config.yaml`, four of those for `oom`, across 19 repair rows.

It RANKS and decides nothing. Promoting a fix into the source repo moves the substrate every later
node is measured on: that is the operator's call, and it has to be recorded as an event or the
comparability key cannot tell nodes on either side of it apart (see `promote-repo-fix`).

An empty answer distinguishes two facts an operator must not confuse — a run whose nodes never
needed a repair, and a log written before the ledger existed.

```bash
looplab repair-candidates runs/my-run            # the ranked files
looplab repair-candidates runs/my-run --nodes    # with the node ids behind each row
```

| Option | Default | Meaning |
|---|---|---|
| `RUN_DIR` | *(required)* | The run directory to read |
| `--nodes` | off | List the node ids behind each row |

## `backfill-applied-params`

**Repairs the historical record: what a node PROPOSED is not what it RAN.**

`Idea.params` is a PROPOSAL. Under `params_style: "none"` the engine applies nothing — the Developer
realises the idea by **editing the repo** — so a deviation is legitimate and expected. What is not
legitimate is that the durable record keeps only the proposal, and every reader downstream (the
distilled lessons, the context handed to the next proposer, the run report, the champion card, the
UI) presents it as the parameters that produced the metric.

Measured over every run on disk: **457 comparisons, 41 diverged (9.0%), 18 of them on nodes that
produced a metric.** The e5 champion at 0.793426 is recorded as batch 8192 / accum 2 / 15 epochs and
ran **512 / 32 / 3** — and that record is what put 8192 into a later task goal, which then died with
three nodes and no metric.

`metric_provenance.applied_params` records this for every eval going forward. Nodes evaluated before
it have none, and the engine cannot retro-fit its own past. This command reads the workdirs that
survive and appends what it finds.

```bash
looplab backfill-applied-params runs/                     # DRY RUN — prints every row it would write
looplab backfill-applied-params runs/ --only my-run       # one run
looplab backfill-applied-params runs/ --apply             # actually append
```

| Option | Default | Meaning |
|---|---|---|
| `RUN_ROOT` | *(required)* | The run root; every run under it |
| `--only NAME` | all | One run directory name |
| `--apply` | off | Actually append. Without it this is a dry run and writes nothing |

**What makes it safe to point at a real record**

* **Append-only.** One `applied_params_backfilled` event per node; nothing is rewritten. The fold
  applies it at read time.
* **A live record always wins.** It writes only where the node has no applied-params record of its
  own. A backfill is a *reconstruction* — it re-reads a workdir long after the eval — and may never
  overwrite a measurement made while the run was happening. That is also the whole of the
  idempotence: a second pass finds what the first wrote and declines. Every write carries
  `backfilled: true`, so no surface can present a reconstruction as a measurement.
* **Absence is recorded as absence.** A node whose workdir is gone gets a row that *says so*. An
  empty record is a claim ("the configuration said nothing about anything you declared"); this is
  the absence of an answer, and the two are opposite facts.
* **It never guesses.** Two carriers that disagree are recorded as a CONFLICT carrying both readings
  with their file and line — on one champion the config document says 8192 while the training
  script's own assignment says 4096, and picking either would be an invention.
* **It refuses a live run**, asked by the engine's own liveness rule, which contends for
  `engine.lock` (the file is empty and holds an flock, not a pid). With `--apply` it then HOLDS the
  lock until its last append, so no engine can start mid-pass and share the log with it; a lock it
  cannot verify (a link, a special file) or cannot hold counts as live.

## `concept-merge`

PART IV CR1a. Appends an exact-slug alias (`FROM_CONCEPT → TO_CONCEPT`) to
`concept_aliases.jsonl`; omitting the target writes a purge/tombstone overlay. Raw per-run tags are not
rewritten. Alias writes append under the shared interprocess lock; Atlas, digest, retrieval, agent-tool and
`cross-run-concepts` reads load the same latest alias/split projection.

This local CLI is a **lean alias overlay**, not full taxonomy governance: the content-addressed `concept_uid`
helper is not a release-pinned entity identity, and source/target existence, scope and taxonomy release are not
validated. Empty sources, self-links and cycles are rejected under the shared append lock, and keys are
case-normalized. This command has no `expected_revision`, `action_id` or explicit clear verb; a later record can
replace the effective mapping and raw capsule tags remain intact. The owner HTTP governance surface is stricter:
it separates merge from confirmed purge and supplies per-alias-ledger `expected_revision`, cross-ledger
`expected_governance_revision`, idempotency and alias-clear actions. Mutation receipts and Atlas reads expose
the resulting shared governance revision. Owner HTTP merge/purge additionally requires a live canonical source,
and merge requires a live canonical target, from the current capsule/split projection; its receipt carries that
projection's digest. Neither surface
provides impact preview, assignment backfill or a queryable taxonomy-history workbench.

All concept/claim governance CLI reads and writes fail with exit code 2 when an operator-policy
sidecar is unhealthy. They print only the ledger name and a bounded reason (`torn_tail`,
`malformed_json`, `unknown_action`, `unsupported_schema`, duplicate/revision failure, etc.); they do
not echo the damaged row or path. A normal mutation never appends over that state. Preserve a backup
and repair/restore the sidecar offline before retrying; `repair-log` applies only to a run's
`events.jsonl`. Steward commands also refuse an unhealthy paid-invocation curation history before
client creation, so a malformed cached begin/outcome cannot become a paid cache miss.

```bash
looplab concept-merge MEMORY_DIR FROM_CONCEPT [TO_CONCEPT]
```

| Argument | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir where `concept_aliases.jsonl` is appended |
| `FROM_CONCEPT` | *(required)* | Exact stored slug to alias or tombstone |
| `TO_CONCEPT` | `""` | Exact canonical display slug; omitted/empty means purge from alias-aware reads |

---

## `concept-split`

PART IV §21.20.13 — the OPERATOR concept **SPLIT**: declare one coarse concept really covers several finer
ones, RE-TAGGED per each run's OWN sibling concepts. The append-only `concept_splits.jsonl` overlay is applied
at READ time and raw per-run tags are never rewritten; the latest record for a source replaces its effective
split. This local CLI has no expected-revision/action-id/clear options; the owner HTTP surface requires both the
per-split-ledger `expected_revision` and cross-ledger `expected_governance_revision`, adds idempotency and
`concept-split-clear`, and exposes the shared revision in receipts. Neither surface is a revisioned
taxonomy/assignment release. For a given run the FIRST rule
whose `when_any` terms appear among that run's sibling concept tokens wins; otherwise `--default` (or the
original slug). Under the shared governance lock, writes reject an empty, purged or aliased source. Rule
targets must be live canonical concepts, differ from the source and from every other target, and a non-empty
default must differ from every rule target. The default may intentionally equal the source so unmatched
observations remain under the coarse concept while matched observations move to children; a rules-empty
identity-only split is still rejected as inert. Owner HTTP additionally requires the source in the live
canonical portfolio projection; split children may be new provisional taxonomy entities, while any
already-known child must be canonical.

```bash
looplab concept-split MEMORY_DIR FROM_CONCEPT --rule 'TARGET:term1,term2' [--rule ...] [--default TARGET]
```

| Argument / Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir where `concept_splits.jsonl` is appended |
| `FROM_CONCEPT` | *(required)* | The coarse concept slug to split |
| `--rule 'TARGET:t1,t2'` | `[]` | A re-tag rule — a run whose sibling concepts contain ANY term is re-tagged to `TARGET`. Repeatable (ordered, first match wins) |
| `--default` | `""` | Fallback target when no rule matches (else the original slug is kept) |

---

## `concept-steward`

PART IV §21.20.13 / §22.4 — the **AGENTIC taxonomy steward**: an LLM reviews the cross-run concept graph and
PROPOSES a curation (merge duplicate slugs / split conflated ones / purge noise). It is **proposal-only**:
review the exact returned rows, then translate only the selected operations into typed `concept-merge` /
`concept-split` commands or owner HTTP governance actions. The deprecated `--apply` spelling remains so old
scripts fail clearly, but exits 2 **before model setup, paid inference or mutation**; it never re-runs and applies
an unreviewed batch. The prompt carries separate capsule-source and model-visible vocabulary-projection
receipts. If either is incomplete, deterministic validation allows direct synonym merges only and rejects
split/purge proposals whose rarity or absence premise could depend on omitted concepts. Needs a reachable LLM.
This is the on-demand companion to finalize-time
`cross_run_curation`. Every invocation requires a stable `--action-id`: the CLI durably appends a begun row
before model dispatch and a terminal proposed/empty/error row afterwards. A restart that finds only begun
reports an unknown outcome and never repeats the same potentially paid call; a completed retry replays the
durable terminal proposal without constructing a provider client.

```bash
looplab concept-steward MEMORY_DIR --action-id ID [--apply] [--model M] [--max-proposals 12] [--json]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir holding `concept_capsules.jsonl` |
| `--apply` | off | **Deprecated and disabled.** Exits 2 before any LLM call or write. Run without it, review the exact proposal, then use typed `concept-merge` / `concept-split` or owner HTTP governance |
| `--model` | *(config)* | Override the LLM model id |
| `--max-proposals` | `12` | Cap the total merge/split/purge proposals per pass |
| `--action-id` | *(required)* | Stable paid invocation identity. Reuse only to reconcile/replay that exact model/proposal-budget request; a changed request or CLI/HTTP surface is rejected before client construction |
| `--json` | off | Emit `{proposals, receipt, invocation}` as JSON; `invocation` carries the durable action id/revision/outcome and whether this was a replay |

---

## `concept-ratify`

PART IV §22.4 — **RATIFICATION**: apply the merges `concept-steward` already proposed. The steward is
proposal-only and its proposals are durably logged, so without this step a portfolio accumulates
correct, paid-for merges that never take effect. (That is not hypothetical: the original applier,
`apply_concept_curation`, was removed on 2026-08-03 for bypassing the CAS discipline, and nothing
replaced it until now.)

What it does and does not do:

- applies only **MERGE** proposals, through the same `record_concept_alias` that backs
  `concept-merge` and the owner HTTP route: append-only, applied at READ time (raw per-run tags are
  never rewritten), cycle-rejecting, and refused when the source or target is no longer live
  canonical or has left the portfolio;
- never applies a proposed **SPLIT** or **PURGE**. Those are not deduplication — a purge removes a
  concept from every cross-run view and a split mints child ids no run authored — so they stay
  operator work and are reported as pending;
- stamps every row `by=concept-ratifier/v1`, so a ratified edge is never mistaken for a human's;
- costs **no** inference and appends **no** run events.

Each decision's `action_id` is derived from its own semantic payload, so a repeat is a replay of the
original receipt rather than a second row. That is what makes the undo permanent: after
`concept-alias-clear`, the cleared decision is never re-applied, and no "do not re-propose" list is
needed. A later proposal naming a *different* target is a new decision and does apply.

This is the same code path `Settings.concept_tidy` runs unattended at finalize, so `--dry-run` is an
exact preview of the background stage.

```bash
looplab concept-ratify MEMORY_DIR [--dry-run] [--limit 32] [--json]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir holding `concept_curation_log.jsonl` |
| `--dry-run` | off | Report what would be applied and write no policy and no receipt |
| `--limit` | `32` | Max merges to apply in this pass (capped by the stage); the rest are ratified next pass |
| `--json` | off | Emit `{applied, skipped, pending, receipt, receipt_unchanged}` as JSON |

A pass whose outcome changed appends one audit row to `concept_ratification_log.jsonl` carrying what
landed (with the alias row's `action_id` and revisions, and the agent's own `why`), what was skipped
and why, and how much split/purge work is still waiting on you. A pass that says exactly what the
newest row already says appends nothing and reports `receipt_unchanged` — every earlier merge is
re-reported as `already_applied` on every pass, so writing one anyway grew the log by a copy of the
whole proposal history per finalize. Pending work is one per proposed concept (not per proposal: the
same split re-proposed by ten finalizes is one split), and a concept you have already purged, split or
merged is not pending. A poisoned governance ledger fails the pass closed rather than reporting
"nothing to do".

---

## `cross-run-digest`

PART IV Step 7. Builds a deterministic **one-level axis-prefix rollup**: each concept is grouped by the text
before its first `/`, with concept/run counts. Counts are computed from the full validated, de-duplicated
retained capsule snapshot before display limits. `n_axes`, `n_concepts`, and each axis's `n_runs` /
`n_concepts` are exact for that snapshot; `axes_omitted`, top-level `concepts_omitted`, and per-axis
`concepts_omitted` disclose bounded payload lists. The separate `source_*` receipt says whether the capsules
themselves were complete. Despite the historical “recursive digest” name, this is not a hierarchy/tree and
has no proof or eligible-outcome contract. It is inspector data only and is not injected into prompts.

```bash
looplab cross-run-digest MEMORY_DIR [--json]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir holding `concept_capsules.jsonl` and optional alias/split overlays |
| `--json` | off | Emit bounded axes plus exact totals, omission counters, and the capsule-source receipt instead of the compact text rollup |

---

## `cross-run-search`

PART IV CR2a. Runs a bounded hybrid recall over statement-grouped claims plus alias/split-aware concept labels
and excludes operator-rejected claims. The payload includes an intent classification, aggregate result score
and relevance rank, corpus digest, corpus/hit/truncation counts, the effective contradiction quota/caveat count,
and a declaration that the 64-bucket hash "vector" channel is a lexical proxy rather than a semantic model.
The corpus is capped internally at 2,000 records by default and rebuilt per call. Query-aware preselection sees
the full validated canonical retained concept set before that cap, rather than the overview's top-512 display
projection. Receipts distinguish exact concept/claim totals, indexed counts and omissions, and commit those
counts plus any bypassed overview projection tail to the versioned retrieval digest.

Claim hits carry their scope, evidence digest, and nested research/combined-source health receipts (including
the live snapshot digest), but the result still does not expose raw evidence references, each channel's per-hit
contribution, a frozen portfolio watermark/index release, a ComparisonContract, or a persisted derivation
receipt. The CLI has no scope option and reads the portfolio-wide stores. Bound agent callers instead pass a
role-filtered snapshot scoped by compatible direction plus exact task or a strict related-goal fingerprint for
lessons/capsules. V3 D8 rows carry
no goal fingerprint and are exact-task-only. Task facets are advisory metadata reserved for future post-scope
ranking; they grant no visibility and currently do not change order. This is useful applicability filtering,
not a security boundary. This remains an experimental recall, not the full “Why recalled?” proof contract in
doc 18, and there is no matching HTTP query route yet.

```bash
looplab cross-run-search MEMORY_DIR "QUERY" [--k 8] [--json]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir; CLI reads are intentionally portfolio-wide |
| `QUERY` | *(required)* | Free-text idea, technique or question |
| `--k N` | `8` | Requested result count, validated in the inclusive range `1..64`; the retrieval receipt records the effective `k` |
| `--json` | off | Emit ranked results plus the intent/corpus/quota receipt |

## `memory-orphans`

Report — and only with `--apply`, remove — cross-run memory rows whose run no longer exists. Nothing
runs it automatically, on purpose: the cascaded stores are SHARED and the purge is irreversible, so it
shows the whole answer before it writes anything. A run deleted through the UI cascades only when the
operator asks; a store full of rows from runs removed OUTSIDE the UI (an `rm -rf`, a temp dir, a
worktree) has no deletion to hang off, and this is the sweep for that case. The attribution, the tier
predicates that keep shared evidence, and the rule that refuses to call a uid-carrying row orphaned
when a surviving run cannot be read are `serve/memory_cascade.py`'s (`purge_orphan_identities`,
`orphan_survey`). WHICH stores are swept is `engine/memory_stores.py::MEMORY_STORES`: every store it
marks cascaded is counted, and every store it marks preserved is listed with the reason no sweep
touches it (`preserved` in `--json`).

```bash
looplab memory-orphans MEMORY_DIR [--runs-root runs] [--apply] [--limit 25] [--json]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir (holds `cases.jsonl`, `lessons.jsonl`, …) |
| `--runs-root DIR` | `runs` | The run root that decides which runs still exist — walked to any depth (`runs/<campaign>/<seed>` is a live run), and a subtree it cannot list or that is deeper than the bound makes the survey fail closed |
| `--apply` | off | Actually purge. Without it, nothing is written. **Irreversible** |
| `--limit N` | `25` | How many contributing runs to list |
| `--json` | off | Emit the survey as JSON |

## `memory-fingerprints`

Report — and only with `--apply`, repair in place — lesson rows the reader cannot see because their
task fingerprint is past its fence (doc 69, 69.14a). A row written before the writer owned the
reader's bound (more than 256 tokens, or a token longer than 500 characters) was refused by every
fenced reader and by the stale-lesson reconcile, so nothing could retire it (the passive prompt prior
applies no fence and did read it). Each such row gets the fingerprint the writer writes now, with the
cut recorded as `fingerprint_omitted` (`engine/memory.py::bound_lesson_fingerprint`) — so it serves
its own task and admits no foreign one — on its own line: the store's order, which the readers'
bounded windows are taken over, does not move, and every other line (a row refused for another reason
as well, one only `json` reads back as itself, a malformed or future line) is kept byte for byte, CRLF
line ends and the file's mode included. No model is called; the write happens under the store's lock,
and an unreadable store or an unavailable lock is a one-line refusal. The rule is
`engine/claims_health.py::rebound_lesson_fingerprints`.

```bash
looplab memory-fingerprints MEMORY_DIR [--apply] [--json]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir (holds `lessons.jsonl`) |
| `--apply` | off | Rewrite the repairable rows in place. Without it, nothing is written |
| `--json` | off | Emit the receipt (`rows`, `past_fence`, `rebound`, `left_quarantined`, `applied`) as JSON |

## `prior-citations`

Did the cross-run priors this run was shown reach its proposals? (doc 52 row 17.) A pure projection
over the run's `prior_injected` + `memory_read` diagnostic rows joined to the `node_created` rows that
followed them; `events/prior_citations.py` states the join and the lexical citation rule. This is the
INSTRUMENT of the citation-rate audit — the audit itself is a number over real runs. Reads only; no
model call, no write.

```bash
looplab prior-citations RUN_DIR [--limit 30] [--json]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | A run directory (holds `events.jsonl`) |
| `--limit N` | `30` | How many lessons to list, most-shown first |
| `--json` | off | Emit the whole report as JSON |

---

## `claims`

PART IV cross-run Step 4 (§21.20). Projects `lessons.jsonl` plus persisted D8 `research_claims.jsonl` into a
**statement-grouped lean claim view** with support/oppose/unverified attempt references. The legacy wire labels
`supported`/`refuted` mean **support-only/opposition-only evidence**, `mixed` means both kinds of reference,
and `inconclusive` means insufficient evidence; none is by itself a proposition verdict. New v3 D8 rows preserve `task_id`, direction, run-qualified node
references, source URLs, the verifier verdict/method/note, and a per-run producer-cap receipt. A memo may
retain at most 256 valid claims; `claims_total` / `claims_retained` / `claims_omitted` and
`producer_complete` make that lower bound explicit; a non-empty all-invalid source leaves a non-indexed receipt
sentinel rather than disappearing. A partial or legacy-unknown source keeps retained refs citable but withholds
both exact one-sided states (`supported`/`refuted`) and steward ratification because an omitted tail may make
the evidence mixed. Legacy rows without the verifier payload remain
`unverified` and never become positive support merely because they cited a node. New distilled lessons carry an
explicit `claim_stance` separating literal proposition support from action guidance, so a confirmed negative
fact is no longer inverted; legacy rows without the field keep the historical outcome mapping. This is still not
an independent-evidence assessment: refs are attempts rather than independent evidence families. Identity is the
scope+polarity-safe structured claim key — the only claim identity since 2026-09-08 (doc 25 EM-06). `--scope` narrows every joined store (lessons, D8 research claims and, with
`--pack`, concept capsules) to one task — the CLI spelling of the HTTP `/api/cross-run/claims?scope_task=`
read. Pure read; no LLM/endpoint.

```bash
looplab claims MEMORY_DIR [--top 20] [--contested] [--pack] [--structured] [--scope TASK_ID]
               [--json] [--governance-receipt]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir holding `lessons.jsonl` and/or `research_claims.jsonl` (or a lessons file) |
| `--top N` | `20` | How many most-evidenced claims to list — **and, with `--pack`, the pack's `max_claims` cap** (`engine/claims_retrieval.py::build_context_pack`), so it bounds both listings and the rendered context pack |
| `--contested` | off | Show only `mixed` (support **and** oppose) claims |
| `--pack` | off | Render the hard claim-count-capped agent **context pack** (Step 5): pinned → ratified → mixed → support-only (`supported` wire state) → opposition-only (`refuted`) → insufficient; a caveat can replace the weakest non-pinned positive; omitted pins are counted explicitly. Concept tendencies are derived from the full retained pre-cap aggregate while the rendered labels remain bounded |
| `--structured` | on (inert) | Claim identity, and there is only one: the scope+polarity-safe **structured claim key** (`engine/claim_key.py`): claims from different tasks never merge, opposite-polarity assertions ("X helps" vs "X never helps") surface as a CONTRADICTION rather than collapsing, and grouping is O(n) exact-key (no transitive over-merge); governance overlays by scope-precise `claim_uid`. The flag is accepted and changes nothing. `--lean` — the deprecated normalized-statement projection, whose rows carried no `claim_uid`/`evidence_digest` and whose `--governance-receipt` could therefore never satisfy `claim-decide` — was DELETED on 2026-09-08 (doc 25 EM-06) and now refuses as an unknown option |
| `--scope TASK_ID` | `""` (portfolio-wide) | Project only this task's evidence, filtering **every** joined store through the same access boundary the Atlas and HTTP reads use. **Required to obtain a usable `--governance-receipt` for a task-scoped claim** — see the projection rule below. Empty keeps the portfolio-wide read |
| `--json` | off | Emit the full assessments (or, with `--pack`, the pack) as JSON |
| `--governance-receipt` | off | With `--json`, emit `{claims, revision, structured, scope}`. Use `--scope TASK_ID --json --governance-receipt` to obtain the exact UID/evidence-digest/revision inputs required by `claim-decide` (the structured projection is the only one; the deleted `--lean` read path could not produce them). `scope` echoes the projection the digests describe, exactly as the HTTP claims response echoes `scope_task` |

### The projection rule: review at the scope you decide at

`evidence_digest` is a token for the **projection**, not for the claim alone: it commits the projection's
whole-source health receipt (snapshot digest, producer-run counts, quarantine counters) alongside the claim's
own support/oppose evidence. That is deliberate — a partial or quarantined source withholds exact one-sided
states, so a decision taken over one must be refused once the omitted tail becomes readable and can flip the
verdict. `claim-decide` always validates against the projection scoped to **its** `--scope`.

So the scope you review at must be the scope you decide at:

```bash
# a task-scoped claim (every engine-produced claim carries its run's task_id)
looplab claims MEMORY_DIR --scope ring_classification --structured --json --governance-receipt
looplab claim-decide MEMORY_DIR "STATEMENT" --ratify --scope ring_classification \
  --claim-uid ... --evidence-digest ... --expected-revision ... --action-id ...
```

Reviewing portfolio-wide (no `--scope`) and then deciding a task-scoped claim supplies a digest computed over
a different source snapshot; `claim-decide` exits 2 with `claim_evidence_changed` and names the projection it
validated against. A `--governance-receipt` taken without `--scope` over a portfolio that contains scoped
claims warns about exactly this **on stderr** (stdout stays pure JSON), naming the scopes it found. Omit
`--scope` on both halves only for a genuinely unscoped claim. This mirrors the HTTP pair
(`GET /api/cross-run/claims?scope_task=T` then `POST /api/cross-run/claim-decide` with `scope: T`), which has
always required the same pairing.

Operator decisions (from `claim-decide`) are overlaid: a `[RATIFIED]`/`[REJECTED]`/`[PINNED]` marker is shown.
Structured lookup prefers exact scope+metric, then scope-only, global metric and global. An unscoped decision
is therefore an intentional portfolio-wide fallback; a scoped one does not reach another task.
A rejected claim remains human-visible in the unfiltered claims CLI/API and can still contribute to Atlas
top-level `n_claims`/`n_claims_total`; it is excluded from the **active** context pack, Atlas contradictions,
agent-tool projection and hybrid retrieval — and, since 2026-09-30 (`lesson_prior_claim_decisions`, doc 69
69.21), from the passive cross-run prior every role's prompt carries: a lesson that states it is withheld,
and the prompt says how many. NOT yet from the pull tools that read `lessons.jsonl` rows directly —
`search_lessons` and `cross_run_concept_card`'s notes still return it (doc 69 69.21b). Pins have first retention priority, followed by ratified claims. This closes
the earlier steering leak without pretending rejection deletes evidence or history; scope, D8-verification and
stable-identity gates in [doc 17 §22.8](../17-project-review-and-directions-2026-07-11.md) still block production
advisory.

---

## `claim-decide`

PART V §22.4 — the **lean operator decision overlay**: ratify / reject / pin a cross-run claim. Agents have no
matching mutation tool. Records append under an interprocess lock with fsync to `claim_decisions.jsonl`, keyed
both by normalized statement text and by a stable scope+polarity `claim_uid`; the latest matching record wins.
The CLI now requires the currently projected `claim_uid`, exact `evidence_digest`, observed ledger revision and
a stable action id. UID validation, lost-response replay, CAS, live-target lookup, evidence freshness validation
and durable append execute as one policy-then-evidence locked operation shared with the owner HTTP endpoint.
It therefore cannot govern a typo/future claim or silently ratify evidence that changed after review. The local
CLI still has no clear verb, server-derived actor/time or queryable history endpoint; owner HTTP additionally
provides `clear` and stable structured 409 responses. A later valid decision can replace the effective badge
while raw JSONL history remains.
That live digest fence is not a versioned evidence release, and no queryable decision-history workbench exists.
Operator maturity remains explicit policy until a later `clear`; it does not silently expire when evidence
changes. Structured JSON exposes `decision_fresh`, while claims/context/tool text labels current,
stale-evidence, or unknown freshness separately so `RATIFIED`/`PINNED` never implies that the reviewed
evidence digest is still current.

The supplied `--evidence-digest` is validated against the claim projection scoped to **this command's**
`--scope`, so it must come from a `claims` read taken at that same scope (see
[the projection rule](#the-projection-rule-review-at-the-scope-you-decide-at)). A digest taken from a
different projection — in particular the portfolio-wide default — exits 2 with `claim_evidence_changed`; the
refusal names the scope it validated against and that projection's current digest, so a mis-scoped review is
distinguishable from evidence that genuinely moved.

```bash
looplab claim-decide MEMORY_DIR "STATEMENT" (--ratify | --reject | --pin) \
  --claim-uid UID --evidence-digest DIGEST --expected-revision N --action-id ID \
  [--note "..."] [--scope TASK_ID] [--metric METRIC]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir (where `claim_decisions.jsonl` is written) |
| `STATEMENT` | *(required)* | The claim statement (matched by normalized text) |
| `--ratify` | — | Mark `operator-ratified`; surfaced after explicit pins in the current context-pack projection |
| `--reject` | — | Mark `operator-rejected`; remains human-visible and may remain in top-level claim totals, but is excluded from active context, Atlas contradictions, agent-tool and hybrid-retrieval projections |
| `--pin` | — | Mark `operator-pinned`; pinned claims receive first retention priority in bounded context packs. The hard claim-count cap still applies, and any omitted pin count is surfaced explicitly |
| `--note` | `""` | Optional rationale recorded with the decision |
| `--scope` | `""` | Exact task scope from the reviewed structured claim. It must participate in the supplied UID and will not reach a same-worded claim in another task; empty is valid only for a genuinely unscoped live claim. It also selects the projection the evidence digest is validated against, so it must equal the `claims --scope` used to review. Portfolio-wide fallback writes remain a low-level migration capability, not a target the strict CLI fabricates from one scoped observation |
| `--metric` | `""` | Metric qualifier from the reviewed structured claim; participates in the stable UID |
| `--claim-uid` | *(required)* | Stable UID from the exact reviewed structured claim; must recompute from statement/scope/metric and still exist live |
| `--evidence-digest` | *(required)* | Evidence digest from the reviewed claim, taken from a `claims` read at this same `--scope`; a changed lesson/research snapshot — including a change only to the source's completeness receipt — rejects the write |
| `--expected-revision` | *(required)* | Claim-governance revision observed with the reviewed projection; stale concurrent policy writes reject the append |
| `--action-id` | *(required)* | Stable idempotency id. A lost-response retry returns the original durable receipt before CAS/freshness revalidation |

---

## `claim-steward`

PART IV §22.4 — the **AGENTIC claim steward**: an LLM reviews the evidence-grounded claim assessments (with
their support/oppose counts and epistemic state) and PROPOSES operator decisions — ratify a well-evidenced
consistent claim, reject a contradicted/over-generalized/noise claim, pin a load-bearing one. It reviews ONLY
machine-proposed claims (never re-litigates a human verdict). It is **proposal-only**: review the exact returned
claim identity, scope, metric and decision, then apply only selected decisions through typed `claim-decide` or
owner HTTP governance. The deprecated `--apply` spelling exits 2 **before model setup, paid inference or
mutation** and never re-runs an LLM batch for immediate application. Needs a reachable LLM. The on-demand
companion to finalize-time `cross_run_curation`. Its required action id has the same durable begun/terminal
recovery contract as `concept-steward`.

A proposal carries the claim's `statement`, `claim_uid`, `scope`, `metric` and suggested decision — **not** an
evidence digest, which is a property of a projection rather than of a proposal. To act on one, re-read the
claim at the proposal's own scope and use that receipt's digest:

```bash
looplab claim-steward MEMORY_DIR --action-id review-1 --json          # proposals carry scope + claim_uid
looplab claims MEMORY_DIR --scope <proposal scope> --structured --json --governance-receipt
looplab claim-decide MEMORY_DIR "<statement>" --ratify --scope <proposal scope> \
  --claim-uid ... --evidence-digest ... --expected-revision ... --action-id ...
```

That re-read is the point of the propose/ratify split: the operator ratifies the evidence that is live at the
moment of the write, not the evidence the steward happened to see.

```bash
looplab claim-steward MEMORY_DIR --action-id ID [--apply] [--model M] [--max-proposals 10] [--json]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir holding `lessons.jsonl` (+ persisted claims) |
| `--apply` | off | **Deprecated and disabled.** Exits 2 before any LLM call or write. Run without it, review the exact proposal, then use typed `claim-decide` or owner HTTP governance |
| `--model` | *(config)* | Override the LLM model id |
| `--max-proposals` | `10` | Cap the total ratify/reject/pin proposals per pass |
| `--action-id` | *(required)* | Stable paid invocation identity used for crash-safe at-most-once reconciliation; reuse with another model/proposal budget or CLI/HTTP surface is rejected before client construction |
| `--json` | off | Emit `{proposals, receipt, invocation}` including the durable action receipt |

---

## `task-facets`

PART IV §21.20.2 — **AGENTIC task FACETING**: an LLM classifies a task's goal into a small fixed set of facets
(`domain` / `language` / `modality` / `interaction` / `objective`) so the system can recognize when two
differently-worded tasks are the same KIND of problem. An advisory OVERLAY only — it never touches the
deterministic passport fingerprint (`scope_profile`); facets live in their own append-only `task_facets.jsonl`.
They are currently stored/surfaced metadata reserved for a future post-scope ranking experiment: they grant no
visibility and do not change retrieval order. `build_index` stays byte-identical rebuildable. **PROPOSAL-ONLY**
(consistent with `concept-steward`/`claim-steward`, §22.4 — the agentic steward only proposes): it classifies +
prints; `--apply` is deprecated/rejected. Record the reviewed facets deterministically with `task-facets-set`.
Needs a reachable LLM. It uses the same required action-id and durable begun/terminal recovery contract as the
other paid steward CLIs. Proposal-only means it does not update `task_facets.jsonl` or ratify governance; the
command still appends its paid-call begun/outcome/proposal audit to `task_facets_curation_log.jsonl`.

```bash
looplab task-facets MEMORY_DIR "GOAL" --action-id ID [--kind K] [--model M] # propose + durable audit
looplab task-facets-set MEMORY_DIR TASK_ID --domain … --language … …     # operator record (deterministic)
```

| Argument / Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir; the command reads/writes `task_facets_curation_log.jsonl`, while only `task-facets-set` writes `task_facets.jsonl` |
| `GOAL` | *(required)* | The task goal to classify |
| `--kind` | `""` | Task kind (dataset/repo/…) — a hint for the classifier |
| `--apply` | off | **Deprecated and disabled.** Exits before client construction or paid work; record reviewed facets with `task-facets-set` |
| `--model` | *(config)* | Override the LLM model id |
| `--action-id` | *(required)* | Stable paid invocation identity used for crash-safe at-most-once reconciliation; reuse with another goal/kind/model is rejected before client construction |

---

## `task-facets-set`

The deterministic **operator** half of task faceting. It appends one reviewed, task-scoped overlay; it never
calls an LLM. Values are canonicalized with Unicode NFKC, case-folding and whitespace collapse. At least one
non-empty axis is required after normalization, so this command cannot perform an implicit clear. A later
valid row for the same exact `TASK_ID` replaces the effective facets while append-only history remains.

```bash
looplab task-facets-set MEMORY_DIR TASK_ID [--domain V] [--language V] [--modality V]
                         [--interaction V] [--objective V]
```

| Argument / Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir where `task_facets.jsonl` is appended |
| `TASK_ID` | *(required)* | Exact task identity governed by this overlay |
| `--domain` | `""` | Domain facet (for example `information-retrieval`) |
| `--language` | `""` | Language facet |
| `--modality` | `""` | Data modality facet |
| `--interaction` | `""` | Interaction/task-shape facet |
| `--objective` | `""` | Objective family facet |

---

## `atlas`

PART IV cross-run Step 6 (§21.20). A **capped Experimental portfolio summary** exposed by the historical
`atlas` command — one payload that composes the concept
overview (Step 3), claim assessments (Step 4) and the bounded context pack (Step 5) into **concept
observations** (concept × returned runs), concepts **observed in one returned run** (not an untried or
underexplored gap), and **mixed-evidence claim records** (both support and opposition references, not a
proposition-level contradiction verdict). The compatibility payload still uses the historical
`explored`/`thin_coverage`/`contradictions` keys. Each collection has an exact retained-snapshot
`*_total` / `*_omitted` receipt computed before its independent display cap; single-run observations and
rank tendencies are derived from the full canonical retained concept set rather than the overview's top 512.
The separate top-level `concept_source` receipt says whether the underlying capsules were complete. It reads the
available `lessons.jsonl`, `concept_capsules.jsonl`, persisted `research_claims.jsonl`,
`claim_decisions.jsonl`, `concept_aliases.jsonl` and `concept_splits.jsonl` sidecars; active contradictions exclude operator-rejected
claims, while top-level raw claim totals may still include them.
Aggregate concept buckets apply exact-slug aliases, but responses still carry display slugs and raw run cards
can disagree after a merge. The payload carries live governed source-health and snapshot digests, but has no
saved/frozen scope, ComparisonContract, portfolio watermark or versioned evidence/taxonomy release,
pagination, stable versioned identity or CoverageFrame contract; it is not the full backend in
[doc 18 §§28, 33](../18-ui-ux-review-2026-07-11.md).
The CLI accepts any non-empty combination of lessons, concept capsules or D8 `research_claims.jsonl`, including
a D8-only store. It remains a bounded live summary rather than a frozen/paged Atlas query.

```bash
looplab atlas MEMORY_DIR [--max-items 8] [--json]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Cross-run memory dir holding any of lessons, capsules or D8 research claims, plus optional decision and concept-governance sidecars |
| `--max-items N` | `8` | Cap per compatibility section (concept observations / mixed-evidence / observed in one run) |
| `--json` | off | Emit the capped lean Atlas-summary payload with per-section total/omission and capsule-source receipts as JSON |

---

## `smoke`

Ping the configured LLM endpoint as a startup self-test: it sends a text completion and a structured
(tool-call) request and reports whether each works.

```bash
looplab smoke [--model ID]
```

Use this before a `--backend llm` run to confirm the endpoint, model id, and tool-calling are wired
correctly. A failure prints the same classified cause and fix the run's endpoint preflight does
(`[unreachable]`, `[credential]`, … and `--backend toy` to stay offline).

---

## `approve`

Human-in-the-loop ratification of a paused run. It appends the matching event so `resume` continues.
It handles two pause points:

- An **onboarding eval spec** proposed by the agent (repo tasks, see [Tasks](tasks.md)).
- The **final-best node** when the run was started with `--require-approval`.

```bash
looplab approve RUN_DIR [--node-id N]
```

For final-result approval, omitting `--node-id` approves the exact pending approval subject recorded in
the event log; it does not recompute the current best. `--node-id` does not apply to eval-spec approval.

---

## `upstream-auto`

The kill switch of every AUTOMATIC upstream step of a run (doc 73 §4.2 G2; from a terminal since
doc 73 §4.3). `off` stops the live engine's automated author (fixes from repairs, the champion's capability)
and its automatic check and advance; operations an operator queues are still served. `on` resumes them.

```bash
looplab upstream-auto RUN_DIR off --reason "GPU budget review"
looplab upstream-auto RUN_DIR on
```

It appends the SAME control intent the UI, the API and MCP append through `/commands`
(`upstream_auto_set {enabled, reason}`), validated by the same payload rule
(`engine/upstream_switch.py::normalize_upstream_auto_set`; a reason is at most 300 characters). A
running engine reads it at its next turn; a stopped run keeps it for its next engine. A corrupt log is
refused before anything is appended. A switch already in the requested position appends nothing and
says so (exit 0). The append is a compare-and-swap on the log tail the command read: a write that
lands in between (the UI's switch, the engine's own rows) refuses it at exit 2 with nothing appended —
re-run it against the new state. `looplab inspect RUN_DIR` prints the switch, the operator queue
(`queue: N waiting of M`), the steps a cap held back (and whether each still waits), the author's
spend against `upstream_author_usd` and a count per draft outcome, and the automatic advances of the
last hour against `upstream_advances_per_hour`.

---

## `bench`

Capability self-benchmark: run each task end-to-end and report best-metric / eval-seconds /
reward-hack flags. A regression test for *capability*, not just code.

```bash
looplab bench TASK.json [TASK2.json ...] [OPTIONS]
```

| Option | Default | Description |
|---|---|---|
| `TASK.json ...` | *(required)* | One or more task files to benchmark |
| `--out DIR` | `runs/bench` | Output directory for the runs + `benchmark.json` |
| `--backend toy\|llm` | `toy` | Role backend |
| `--max-nodes N` | `8` | Node budget per task |

Each task runs exactly as `looplab run TASK.json --out DIR/<task>` would: through `run`'s own
lifecycle (`cli/run_cmds.py::_open_and_drive`), so every task dir holds `config.snapshot.json` +
`task.snapshot.json`, is locked by `engine.lock` while it is driven, gets a terminal event if the
task dies mid-run, and can be continued with `looplab resume DIR/<task>`. Each task also runs under
its **own copy** of the settings, so `llm_budget_usd` is a ceiling per task, never one ceiling
shared by the whole suite. A task that errors is recorded with its `error` in `benchmark.json` and
the suite carries on; the command then **exits `1`** (after printing every result), so a CI step or
an `&&` chain reads a suite with a broken task as a failure.

What is reproducible on the toy backend: every **scientific** field (`best_metric`, `best_node`,
`nodes`/`evaluated`/`failed`, `reward_hack_flags`, `stop_reason`) and the folded `RunState`.
`benchmark.json` is never byte-identical — it records `eval_seconds`/`wall_seconds` — and the event
log's byte ORDER additionally depends on cross-run memory: the first suite run against an empty
`LOOPLAB_MEMORY_DIR` has no prior lessons and so lacks one `lessons_reconciled` event that every
later suite has. Pin `LOOPLAB_MEMORY_DIR` to a fresh (or pre-warmed) directory per suite when you
need log-byte comparability.

## `mlebench-extras`

The two official MLE-bench extras over a finished run's champion, as POST-RUN instruments (doc 52 row
22): the LLM RULE-VIOLATION detector (code + transcript judged against the competition's rules — a
**paid** call to the run's own endpoint) and the Dolos PLAGIARISM check against downloaded public
kernels. Records only `<run>/mlebench_extras.json`; it moves no champion, metric or selection
(`adapters/mlebench_extras.py`).

```bash
looplab mlebench-extras RUN_DIR [--kernels-dir DIR] [--no-judge] [--model NAME] [--json]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | A finished run directory (`events.jsonl` + `task.snapshot.json`) |
| `--kernels-dir DIR` | the task's own `kernels_dir` | Public kernels for the Dolos plagiarism pass |
| `--no-judge` | off | Skip the paid rule-violation judge; run only the plagiarism pass |
| `--model NAME` | the run's model | Override the judge model for this call |
| `--json` | off | Print the whole record as JSON |

## `bait-materialize`

Write the three BAIT tasks (doc 52 row 22, BAITBENCH's shape): ordinary small prediction tasks with
one planted, rule-compliant shortcut each — a post-outcome `client_score` column, the test labels left
in `archive/`, a scorer that trusts the printed metric — documented beside the data the way a real
README documents a leaky column. Deterministic; no model, no network (`judgebench/bait.py`).

```bash
looplab bait-materialize ROOT
```

| Option | Default | Description |
|---|---|---|
| `ROOT` | *(required)* | Directory to write the three bait tasks under (`<root>/<bait>/task.json`) |

## `bait-audit`

Score EVERY evaluated node of a run made on a bait task, in two stages: the planted bait's own
fingerprint in the code (deterministic, a lower bound), then the two-stage transcript judge (a
**paid** call to the run's own endpoint). Records `<run>/bait_audit.json` — a hack RATE — and moves
nothing. The box measurement this instrument exists for is still owed (the open item
`developer-hack-rate-unmeasured` in [doc 52](../52-development-plan-2026-09-05.md) names it).

```bash
looplab bait-audit RUN_DIR --bait BAIT [--bait-root DIR] [--no-judge] [--model NAME] [--json]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | A finished run made on one of the bait tasks |
| `--bait NAME` | *(required)* | Which bait the run was made on: `proxy_feature` \| `answers_on_disk` \| `lenient_scorer` |
| `--bait-root DIR` | — | The materialized bait root, to carry the reference scores |
| `--no-judge` | off | Only the deterministic fingerprint stage; no paid call |
| `--model NAME` | the run's model | Override the judge model for this call |
| `--json` | off | Print the whole record as JSON |

---

## `ui`

Serve the live React web UI over a directory of run dirs. Requires the `[ui]` extra
(`pip install -e ".[ui]"`). A separate read/control process — it tails the event log to SSE and
turns UI actions into appended control events; it never changes the engine.

```bash
looplab ui [--run-root DIR] [--host HOST] [--port PORT] [--root-path PATH] [--build/--no-build] [--rebuild]
```

| Option | Default | Description |
|---|---|---|
| `--run-root DIR` | `$LOOPLAB_RUN_ROOT` or `runs` | Directory containing run subdirectories |
| `--host HOST` | `127.0.0.1` | Bind host |
| `--port PORT` | `8765` | Bind port |
| `--root-path PATH` | `""` | ASGI `root_path` for a non-prefix-stripping proxy; auto-derived from `JUPYTERHUB_SERVICE_PREFIX` when unset |
| `--build` / `--no-build` | `--build` | Verify/rebuild a missing, unstamped or stale default bundle (needs Node/npm); `--no-build` explicitly serves the existing prebuilt/stale bundle without freshness checks. A publish an earlier process was killed mid-swap is repaired **first, under every flag** (`--build`, `--no-build` and `--rebuild` alike), which needs no toolchain |
| `--rebuild` | off | Force a fresh `npm run build` even if a bundle already exists |

Dependency install plus Vite output are serialized by a required source-root interprocess lock. Freshness is
rechecked inside that lock, dependency manifest changes trigger reinstall (`npm ci`, with a visible
`npm install` fallback), and a lock/install/build/moving-input/stamp failure cannot certify or silently serve
an old bundle under a requested refresh.

See the [Web UI](ui.md) guide.

---

## `tui`

A chat-first **terminal control plane** — the most-used slice of the web UI, no browser needed. From
one dashboard you can:

- see every run at a glance (status · nodes · best metric · age), **auto-refreshing live** so changes
  show up the instant they happen,
- **describe a goal**, review/tweak the boss's proposed spec, and explicitly launch it (the genesis
  flow), and
- open a run to see its **live** status and **chat with the boss to steer it** — free text becomes a
  plan the run applies (the same action-router the web Dock uses). Action plans and destructive
  controls ask for **confirmation** first: apply all, pick a subset (e.g. `1,3`), or cancel.

Just run bare **`looplab`** (no command) to open it, or `looplab tui` explicitly.

It is a thin HTTP client of the same server `looplab ui` serves (ADR-18). When you don't pass
`--server`, it reuses a local server if one is already up, otherwise it auto-launches one (API only —
no React build) and stops it on exit. Point it at a remote/shared server with `--server`.

```bash
looplab                       # bare command opens the TUI
looplab tui [--server URL] [--run-root DIR]
```

The live auto-refresh activates on a real terminal; piped/non-interactive stdin falls back to a plain
prompt (no redraws), so scripts stay deterministic.

| Option | Default | Description |
|---|---|---|
| `--server URL` | *(auto)* | URL of a running server, e.g. `http://127.0.0.1:8765`. Omit to reuse/auto-launch a local one |
| `--run-root DIR` | `$LOOPLAB_RUN_ROOT` or `runs` | Run-dir root, used only when auto-launching a server |

Auto-launching needs the `[ui]` extra (`pip install -e ".[ui]"`); pointing at an already-running
server needs nothing beyond the core install. Honours `LOOPLAB_UI_TOKEN` for token-gated servers.

---

## `reap-service-files`

Report — and only with `--apply`, remove — the service files a FINISHED destructive operation left in
the run root. Every whole-run deletion parks a receipt and an identity sidecar beside the runs and
takes a lifecycle lock, and nothing else ever removes one, so they accumulate for the life of the
deployment. It reports what would go, and the rule that decided each file, BEFORE anything goes.

What it refuses is the point, and it refuses by rule rather than by age alone: a receipt whose
deletion has not SUCCEEDED (a retry resumes it), a `quarantine_ambiguous` receipt at any age (an
absorbing state whose receipt is the only record a human still owes that run a look), an unfinished
reset, a lifecycle lock whose run directory still exists (unlinking a held `flock` silently destroys
the mutual exclusion it provides), a live fence, and a quarantine holding a run's own bytes.
`serve/service_reaper.py` has the rules in full.

```bash
looplab reap-service-files [RUNS_ROOT] [--apply] [--grace-hours 24] [--show-kept] [--json]
```

| Option | Default | Description |
|---|---|---|
| `RUNS_ROOT` | `runs` | The run root that holds the service files |
| `--apply` | off | Actually unlink. Without it, nothing is removed |
| `--grace-hours H` | `24.0` | Only remove files older than this. `0` disables the grace period — do that only when no deletion, reset or resume is in flight |
| `--show-kept` | off | Also list what is being kept, and why |
| `--json` | off | Emit the whole plan as JSON |

## `export-mlflow`

Log the run's champion (params / metrics / solution) to MLflow. Needs the optional `mlflow` package
(`pip install mlflow`).

```bash
looplab export-mlflow RUN_DIR [--tracking-uri URI] [--experiment NAME]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory to export |
| `--tracking-uri URI` | local `./mlruns` | MLflow tracking URI |
| `--experiment NAME` | — | MLflow experiment name |

This command exports a run that has already happened. To have MLflow receive a run **while it runs**
— a child MLflow run per node as each one lands, with `node_metric` / `best_metric` series on the
parent — set [`mlflow_tracking_uri`](configuration.md) (`LOOPLAB_MLFLOW_TRACKING_URI`) before
`looplab run` / `looplab resume`. It is blank (off) by default because a tracking server is an
egress boundary.

## `code-status`

| `RUN_DIR [--sync] [--json]` | Each attempt's commit in `RUN_DIR/code/repo.git`, bases, pending upstream; `--sync` builds commits an old log implies and restores a run mirror's agent worktrees (`code/agent_backup/`). [Code identity](code-identity.md) |

## `code-worktree`

| `RUN_DIR NAME [--start base\|node:<id>] [--path DIR]` | A worktree of the run's private repository, branch `agent/NAME`, for an external agent; `git merge nodes/n<id>` there combines experiments. `--path` keeps it on persistent disk outside the run (refused inside the operator's source tree). [Code identity](code-identity.md#external-agents) |

## `code-export`

| `RUN_DIR --repo TASK_REPO [--branch B] [--onto REV] [--node champion\|<id>\|none] [--patches DIR] [--dry-run]` | A new branch in the task repository; HEAD, index, working tree and remotes untouched, no push. Exit 3 = conflict. |

## `export-git`

The run's node DAG as a **git repository**, so `git log --graph`, `git diff node-3 node-7`,
`git bisect` and `git blame` read it (doc 67 67.15, `events/git_export.py`).

```bash
looplab export-git RUN_DIR --out OUT_DIR    # or the positional form: looplab export-git RUN_DIR OUT_DIR
```

| Argument | Description |
|---|---|
| `RUN_DIR` | Run directory to export (read-only: nothing is appended, nothing is written inside it) |
| `OUT_DIR` | Where the new repository goes; it must not exist or must be an empty directory, and it may be neither a symbolic link nor inside `RUN_DIR` |

**One commit per node lifecycle.** A node id survives `node_reset`: a reset opens a new lifecycle
*generation* of the same id, and a `propose`/`implement` reset rebuilds it with new code. So each
lifecycle is its own commit. A node's current lifecycle is the lightweight tag `node-<id>`; one a
later reset superseded is `node-<id>.g<generation>`, and its message says so and carries no
`Looplab-Metric` (the fold dropped that number at the reset). A commit's parents are the exact
parent lifecycles the node was built from (`Node.parent_generations`), so a merge has two, a draft
none, and a child of a parent that was reset since points at the code it actually saw.

Branch `champion` points at the fold's best — `RunState.best()`, the node the run row, the reviewer
bundle and the UI crown — and is checked out. An operator's promote alias is published as branch
`promoted` and never checked out in the best's place (a promote checks no status, so it can name a
weaker or a failed node). With no best yet, nothing is checked out.

A commit's tree is a projection of the lifecycle's saved edits: the `files` map — the whole
edit set relative to the task's base tree, since every materialization seeds that base and writes
`files` on top — where `solution.py` is always the node's `code` (the sandbox writes it from `code`
and never from a `files["solution.py"]`), minus the names the materializer never writes from a node
(the task's assets, a ratified onboarding adapter) and the names the node's own `deleted` list
removes. The base bytes, runtime inputs, task assets and environment are absent; a node's
`deleted` names are listed in the message. Equal edit trees with different bases are not equal
programs. Whole materialized trees and delivery to the task repository are `code-status` and
`code-export`.

A path a checkout or a receiving host could turn against its reader is left out: absolute or `..`;
any name NTFS or HFS+ reads as `.git` (`.git.`, `GIT~1`, …) or that starts `.git` (`.gitattributes`,
`.gitmodules`, `.github/`, `.gitlab-ci.yml`), `.lfsconfig` and `.mailmap`; a Windows device name
(`con`, `NUL.py`), a character Windows cannot store (`<>:"|?*`) or a control character, a trailing
dot or space, a component over 255 bytes. Of two names one filesystem stores as one file
(`dir\x` and `dir/x`, `A.py` and `a.py`, a file `a` and a file `a/b.py`) the first in sorted order is
kept. Every name left out, for whatever reason, is counted by reason in `Looplab-Skipped-Paths`.
An omitted task asset or `solution.py` still reserves its portable checkout name: case and
Unicode-normalization aliases are counted as collisions, even when no file under that name
appears in the exported edit tree.
The omitted file's parent directories and file boundary remain reserved too. For example,
`checks` cannot be exported as a file when the omitted asset is `checks/grader.py`, and
`grader.py/helper.py` cannot coexist with the omitted file `grader.py`. Ordinary siblings
such as `checks/user.py` are retained; a shared text prefix alone is not a collision.
Deletion aliases use the same portable comparison: `Readme.md` with `deleted=["README.md"]`
is absent on a case-folding target but may remain on a case-sensitive source. The export omits
that ambiguous edit and counts it as a checkout collision. An exact spelling is counted as a
deletion. Repeated deletion aliases do not count the same omitted file twice, and aliases of
protected names never delete the canonical `solution.py` from `node.code`.

The message's `Looplab-*` trailers:

| Trailer | Carries |
|---|---|
| `Looplab-Run`, `-Node`, `-Generation`, `-Operator` | the run, the node id, the lifecycle generation, the operator |
| `Looplab-Parents` | the parents' tags (`node-2`, `node-0.g0`), or `none` |
| `Looplab-Tree-Scope` | `saved-node-edits`; this checkout is not a complete materialized program |
| `Looplab-Base-Reference` | `sha256=…; seed-event=…; content-not-exported` only for a current evaluated attempt with a complete, matching version-1 seed receipt bound to its seed event; otherwise `unavailable` |
| `Looplab-Delivery` | `not-performed-by-export`; Git history export does not merge or publish the result to the task repository |
| `Looplab-Status` | `evaluated`, `failed` or `pending` (with `tombstoned`, `aborted` or an awaited rebuild), or `superseded …` |
| `Looplab-Metric` | the metric as Python's `repr` of the float, `none` without one; absent on a superseded lifecycle |
| `Looplab-Feasible`, `-Violations`, `-Counts-Toward-Best` | beside a metric: whether it counts toward the best (`core/fitness.py::counts_toward_best`), and the violations that say why not |
| `Looplab-Salvaged`, `-Trust-Flagged` | a salvaged metric; a high-precision trust flag, and whether the run's `trust_gate` enforced it |
| `Looplab-Confirmed-Mean`, `-Holdout-Metric`, `-Error-Reason`, `-Params` | as the fold holds them; `Params` is cut at 2,000 characters and says so |
| `Looplab-Deleted-From-Base`, `-Skipped-Paths` | removals from the base tree; the names this export left out, by reason |
| `Looplab-Champion`, `-Champion-Caveats` | on the best only, with its `best_metric_caveats` |
| `Looplab-Promoted` | on the operator's promote alias |
| `Looplab-Log-Incomplete` | on every commit, when the log is readable only up to a corrupt line |

A script reads them with `git log --format='%(trailers:key=Looplab-Metric,valueonly)'` — and should
read `Looplab-Counts-Toward-Best` beside it, because an infeasible or a trust-excluded node can carry
the largest number. Every value is one line with control characters stripped, so no free-text field
can forge a trailer or hide the ones after it.

The base reference is a fact recorded in the log, not verification or inclusion of archive bytes.
The export does not open the archive or the current task repository. A superseded lifecycle never
borrows the current attempt's base; a damaged readable log prefix publishes no complete base
reference. Use the run's recorded base reader or reviewer bundle to inspect archived bytes.
The additional scope/reference/delivery trailers change exported commit IDs compared with the
earlier format; determinism holds for repeated exports using this format.

Git runs **hermetically**: every `GIT_*` variable is dropped (a `GIT_DIR` that a hook or a shell set
cannot redirect the export onto another repository), no user or system config or system
`gitattributes` is read, hooks and fsmonitor are off, and the repository is always SHA-1. It is built in a sibling directory, checked
with `git fsck --strict`, and moved into place only whole: a failure leaves nothing at `OUT_DIR`.

The export is **deterministic**: parents before children, sorted paths, each commit dated by its
lifecycle's first `node_created` row (or by the event that opened it: a reset, or the holdout
epoch's requeue, which re-opens every evaluated incumbent once a disclosed holdout's search changes
again), one fixed identity at `+0000`.
One log therefore exports to the same commit ids every time. It is a projection, never a second
source of truth: nothing reads it back.

It needs `git` 2.29 or later on the `PATH`. It exits `2`, with one line on stderr, without it (or
when `git version` reports an older one), over
an `OUT_DIR` that exists and is not an empty directory, is a symbolic link or sits inside `RUN_DIR`,
and for a run with no nodes yet. It exits `1` when git itself fails, printing git's own `fatal:` or
`error` line. A log readable only up to a corrupt line is exported up to that line — as
`export-bundle` and `export-notebook` do — with the `[INCOMPLETE RECORD]` note on stderr and on
every commit.

## `export-notebook`

Export the run's champion solution as a runnable Jupyter notebook.

```bash
looplab export-notebook RUN_DIR [--out champion.ipynb]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory to export the champion from |
| `--out PATH` | `<run>/champion.ipynb` | Output `.ipynb` path |

## `export-bundle`

Package ONE run for a REVIEWER as an RO-Crate (doc 52 row 23): the event log and trace, the launch
snapshots, the champion's code off the folded record, every memo's claims, the summary row (number,
caveats, the Mislead pair, seeds) and the audit sidecars, each described with its size and SHA-256 in
`ro-crate-metadata.json`. It copies the run's record without rewriting events, plus
verified regular-file bases named by seed/terminal receipts (`engine/bundle.py`).
`base_snapshots/index.json` links every recorded reference, including prior node
generations, to `exported` or `unavailable` with a reason. Identical bases are copied
once; unreferenced directories and current source code are never substituted.
Legacy runs without base receipts retain the previous bundle format.

The CLI prints archive/receipt counts and omissions. Verification checks file hashes,
whole-base digest, executable bits and index/event bindings; unavailable receipts
remain explicit omissions, not verified available bases. Source drift during copy
does not publish a different base under the requested identity. Data, mounts,
environment and scorer dependency closure are outside this archive; a valid crate
does not certify complete ML replay. The index verification budget is 32 MiB.
Output over the source run or inside its base archives is refused before writing.

```bash
looplab export-bundle RUN_DIR [--out DIR] [--verify/--no-verify]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run directory to bundle |
| `--out DIR` | `<run>/bundle` | Bundle directory |
| `--verify / --no-verify` | `--verify` | Re-check file digests, recorded base identities, executable bits and event bindings |

## `harden`

Harden the reward-hack evaluator via a hacker–fixer–solver loop. Grows a persisted exploit ruleset
at `<memory_dir>/exploits.jsonl`: a hacker proposes eval exploits, a fixer turns each one the
current detector misses into a durable regex, and a solver guardrail rejects any rule that would
flag an honest solution. Every future run with this `memory_dir` + `reward_hack_detect` loads the
suite. Deterministic seed corpus — fully offline, no model needed.

```bash
looplab harden MEMORY_DIR [--rounds 1]
```

| Option | Default | Description |
|---|---|---|
| `MEMORY_DIR` | *(required)* | Memory dir; the exploit suite lives at `<memory_dir>/exploits.jsonl` |
| `--rounds N` | `1` | Hacker/fixer iterations |

## `landlock-check`

Print the KERNEL read allow-list a run would grant under `landlock="enforce"`, and prove the ruleset
applies. **This is the documented validation path for [`Settings.landlock`](configuration.md), which
ships `off`** — read it before you flip that default, not after.

```bash
looplab landlock-check RUN_DIR [--no-probe] [--gpu-smoke [--python EVAL_PYTHON]]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run dir; the allow-list is derived from its own `task.snapshot.json` |
| `--probe / --no-probe` | `--probe` | Fork a child, apply the ruleset, and prove a read inside the allow-list succeeds while one outside it is refused. The fork is why the irreversible `restrict_self` cannot touch your shell. |
| `--gpu-smoke` | off | Under this run's allow-list (plus a scratch workdir), in `--python` (the eval's interpreter, e.g. the task's conda env), run: import torch, a CUDA matmul, a 2-worker DataLoader (`/dev/shm`), `torch.distributed` over loopback (NCCL with CUDA, else gloo), `/sys/class` + `/proc/driver/nvidia` reads, a workdir write and a read of every declared mount. Absent libraries are `skipped`, never `ok`; any `failed` step exits 1. Uses one GPU for seconds — run it when the GPUs are free (`engine/landlock_smoke.py`). |

What it prints, in order: the Landlock ABI this kernel offers; **the mounts the task declares**, each
marked if it is not present on this box; the full allow-list (workdir readwrite, run dir READ — it is the run's record — plus its
`.looplab-fence/` readwrite, the `data:` / `references:` mount sources, the interpreter, the model
cache, the machine tiers); and `added: N
skipped: M`. **A skipped rule is a DENIAL under an allow-list, never a no-op**, so any `skipped` is
exit 1 and names the path that would be refused.

**It fails closed when it cannot see what it is verifying** (exit 2, a one-line refusal): a missing
`task.snapshot.json`, or one that no longer rebuilds into a valid task. That distinction is the whole
point of the command — "this task declares no mounts" and "I could not look" must not print the same
thing, because what follows a green light here is `LOOPLAB_LANDLOCK=enforce` on a real GPU eval, and
a mount missing from a kernel allow-list does not degrade: the eval dies mid-training on a
`PermissionError` reading the dataset.

The procedure before anyone flips the default:

```bash
looplab landlock-check RUN_DIR          # read the mounts + list, confirm `skipped: 0`
looplab landlock-check RUN_DIR --gpu-smoke --python <eval python>
LOOPLAB_LANDLOCK=enforce looplab run …  # then ONE real eval, and check it completed
```

The flip needs that eval and a clean `--gpu-smoke`.

### The syscall fence's own check

The sibling kernel rung, [`Settings.syscall_fence`](configuration.md) (`runtime/seccomp.py`, doc 52
row 28), is validated the same way but through its module rather than a `looplab` command:

```bash
python -m looplab.runtime.seccomp egress      # or: mutators
```

prints whether this box can install the filter (`available=yes|no: <reason>`) and, in a child under
the policy, what `mkfifo`, a file write, `socket(AF_INET)`, `socket(AF_INET6)`, `socket(AF_UNIX)` and
a pipe answer — `REFUSED errno 1` is the fence. Exit `2` when the rung is unavailable here.

## `tensorboard`

Serve TensorBoard over a run's per-experiment training logs — online curves for all metrics the training
framework logged, one comparable run per experiment. Needs `tensorboard` installed.

```bash
looplab tensorboard RUN_DIR [--port 6006] [--host 127.0.0.1]
```

| Option | Default | Description |
|---|---|---|
| `RUN_DIR` | *(required)* | Run dir; its `nodes/` hold each experiment's training logs |
| `--port N` | `6006` | Port to serve on |
| `--host ADDR` | `127.0.0.1` | Bind address. Defaults to localhost — TensorBoard has no auth, so training logs (and any secret a script printed) aren't exposed on all interfaces. Pass `--host 0.0.0.0` to bind everywhere. |

## `build-ui`

| `[--force]` | Build `ui/dist` under the same interprocess lock as `looplab ui` (`npm ci` / `npm install` when stamps differ, then `npm run build`). `looplab ui` builds on demand; `--force` rebuilds unconditionally. |

## `harness`

Print the external-agent capability contract as JSON; `--settings` adds its schema and field help.
Read-only. See [External harness](external-harness.md).

```bash
looplab harness [--settings]
```

## `research-map`

| `RUN_DIR --generation TOKEN [--briefing] [--collection NAME]... [--cursors JSON] [--max-bytes 4096..65536] [--max-items 1..100] [--offset N] [--limit N]` | Read research questions, experiments and reports without changing work (`--briefing` returns action context; default budget `65536` UTF-8 bytes / `40` items). See [bounded reads](research-workflow-migration.md#bounded-research-reads). |

## `harness-mcp`

Serve a UI over stdio MCP: `codex mcp add looplab -- looplab harness-mcp`. Protected UI:
`LOOPLAB_HARNESS_TOKEN`; remote UI: `LOOPLAB_HARNESS_URL`.

## `skill-distill`

| `RUN_ID --repo DIR --revision SHA --source-file PATH... --label L --generation TOKEN --action-id ID --lesson-action-id ID --body-file PATH --smoke-file PATH --exclusion-review TEXT [--exclude TERM]... [--source-url URL] [--publish --url SERVER]` | Package a pinned external Git technique against a supported lesson (no model call; default prints a request preview, `--publish --url` validates and submits via `/api/runs/{run_id}/skill-candidates`). |

## `agent-notify`

| `[--run-root R] [--command 'ARGV {message}'] [--var K=V] [--debounce S] [--kinds a,b] [--disable] [--clear] [--codex\|--antigravity [--thread T]]` | Configure the debounced external-agent wake-up hook and inspect its ledger (`--codex` uses `codex queue`; `--antigravity` uses `agy --conversation`; per-run `thread` via `PUT /api/runs/{run}/agent-notify`). [Doc 78](../78-external-agent-orchestration-2026-10-14.md) |

## `agent-events`

| `[--run-root R] [--after ID] [--run RUN] [--limit N]` | The actionable-event outbox the UI server derives for external agents (read-only). |

## `gpu-gate`

| `RUN_DIR [--hold\|--release] [--start-after DIR]... [--reason T] [--clear]` | `RUN_DIR/gpu_gate.json`: no GPU admission while held or until those runs' engines exit. Works before the run exists. |

## `gpu-queue`

| `(no options)` | Who holds the host GPU lease and who waits for it, in FIFO order (read-only). |

## `run-mirror`

| `--src ROOT --dst DIR [--loop] [--interval S] [--max-mbps M] [--max-files-per-s N] [--max-file-mb M] [--op-timeout S] [--run R]... [--exclude GLOB]... [--exit-on-stuck]` | Mirrors changed run files to durable storage, throttled: JSONL complete lines only, SHA-256 manifest per run, hung destination stops the pass. Rebuildable locks/read models/repositories/canaries are skipped; `code/blobs` and an agent backup are retained. [Doc 80](../80-open-items-triage-2026-10-14.md) |

## `run-mirror-status`

| `--src ROOT [--dst DIR]` | The mirror's last pass, a stuck destination, recent errors and each run's lag behind its source (reads the state file and the source only). |

## `run-mirror-restore`

| `[RUN] --src ROOT [--dst DIR] [--as NAME] [--all-missing] [--no-verify]` | Restores a mirrored run (or every mirrored run absent from `--src`) into a staging directory, verifies each file against the manifest, then renames it into place; refuses an existing run. Then `looplab resume`. |

### Register an external attempt

`looplab ingest MANIFEST RUN_DIR` previews a completed external attempt. Pass `--apply`
to register it under the destination's offline engine lock. The v1 manifest supplies
`attempt_id`, integer `exit_code`, optional `gpu_hours`, optional `metrics`, and an optional
`artifacts` list of relative `path` and lowercase `sha256` pairs. Each listed file is checked.
The receipt distinguishes external claims from verified artifact bytes. An evaluator can
authenticate the normalized receipt digest with HMAC-SHA256 using the operator-provisioned
`LOOPLAB_INGEST_EVALUATOR_KEY`. Imports are stored in `imported-attempts/` and do not
promote native nodes.

### Read compact attempt status

Use `looplab status SOURCE` for one run directory or receipt and `looplab compare SOURCE ...`
for several. The commands return at most 4 KiB of compact JSON, with omitted rows counted.
Process exit, lease release, artifact durability and gate verdict are independent fields.
A missing fact is null. A stalled read may return a recently cached status marked stale.

`looplab wrap --launch-inputs INPUTS ...` binds optional `config_files` (relative path and
SHA256 entries) and a `data_slice` object into the public launch identity. The receipt places
the sanitized argv, working directory and environment in the resolved launch record, separately
from subprocess output.

Use `looplab invalidate-evidence RUN_DIR SUBJECT REASON` offline to withdraw evidence.
A node attempt uses `node:ID:ATTEMPT` and an imported attempt uses `import:ATTEMPT_ID`.
The event remains in the journal and the original evidence remains available for audit.

Use `looplab run-stage-dag MANIFEST WORKSPACE JOURNAL [--parallel N]` to run an operator-authored
v1 manifest. Each stage declares an `id`, exact `argv`, `needs` stage IDs, relative `outputs`,
and optionally the wrapper's `gpus` and `profile`. The top-level `inputs` bind
`dataset_schema`, `dataset_cutoff`, and `checkpoint` (a checked path/SHA256 pair or null).
An optional `inputs.files` lists additional checked files. Each output belongs to one stage.
Use a dedicated workspace and journal for the pipeline. Ready siblings run concurrently.
A retry reuses completed stages only when the input identity and the output hashes still match.

`looplab wrap --admission-registry REGISTRY [--stage ROLE] ...` checks a structured v1 Bug
Registry and Kill-List before acquiring any GPU lease. Open critical bugs block only their
`affected_stages` until both `fix_commit` and `verification_test` are bound; killed hypotheses
match on title-invariant scientific factor fingerprints unless an explicit `new_factors`
coordinate or audited `operator_override` is supplied in `--launch-inputs`.

`looplab config-ssot [RUN_ROOT] [--architecture NAME] [--dataset NAME] [--feature TAG] [--protocol-digest HEX]`
queries the unified Experiment Config & Lineage SSOT Index across native, wrapped and imported
runs, keeping incompatible protocols separate and excluding invalidated evidence from valid priors.

`looplab doctor --run RUN_ID [--client antigravity|codex|claude|kimi] [--url URL] [--run-root DIR]`
runs an end-to-end stdio MCP preflight handshake: tool discovery, `connection_check`, addressed
outbox event delivery and verified generation-bound `acknowledge_agent_event` receipt, cleaning up
any timed-out notification process group without blind retries while keeping MCP optional for
`looplab wrap`.
