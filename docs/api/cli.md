# CLI Reference (`ll` / `looplab` / `python -m looplab`)

Protocol/run commands emit JSON by default (status/inspection commands accept `--json`); exit `0` on `2xx` (`SUCCEEDED`/`REUSED`), or `1` on errors/timeouts.

## Environment
- `LOOPLAB_STATE_DIR` (default `.looplab`): state root (`control.sock`, `authority.sqlite`, `artifacts/`).
- `LOOPLAB_SOCKET` / `LOOPLAB_URL`: Unix socket or `http(s)://host:port`.
- `LOOPLAB_OWNER_TOKEN` / `LOOPLAB_WORKER_TOKEN`: header tokens (`X-LoopLab-Owner` / `X-LoopLab-Worker`).
- Stage exports: `LOOPLAB_METRICS_PATH`, `LOOPLAB_OUT_DIR`, `LOOPLAB_STAGE_DIR`, `LOOPLAB_RUN_DIR`, `LOOPLAB_STAGE_INPUTS`, `LOOPLAB_GPU_INDICES`, `MASTER_PORT`.

## Lifecycle & Protocol Verbs (`4+2`)
- **`ll start [STUDY_ID] --request JSON|@FILE|-`** — Create/resume study (`create_spec`, `domain`, `preset`, `mode`, `protocol.eval_contracts`).
- **`ll submit [STUDY_ID] [--kind KIND] [--request ...]`** — Commit `card`, `experiment`, `eval`, `adopt`, `artifact`, `problem`, `lesson`, `verdict`, `amend`, `disclosure`.
- **`ll status [STUDY_ID] [--detail meter|full] [--telemetry]`** — Compact `<=2 KiB` meter or full snapshot + telemetry.
- **`ll wait TARGET [TARGET ...] [--timeout-s S]`** — Block until studies, attempts (`>=8`-char prefix ok), stages, or obligations settle.
- **`ll next [STUDY_ID] [--claim] [--kinds KIND] [--timeout-s S] [--lease-ttl-s S]`** — Peek, claim, or renew (`--renew-obligation-id ID --claim-rev N`) work.
- **`ll ack --obligation-id ID --claim-rev N --status ok|partial|failed --envelope JSON [--payload JSON]`** — Settle claimed obligation.
- **`ll finish [STUDY_ID] --intent complete|abort --summary TEXT [--fact-refs JSON|REF] [--findings JSON|TEXT]`** — Drain/abort into `COMPLETED`/`ABORTED`.

## Execution, Branching & Queue Steering
- **`ll run --study-id ID [STAGE_FLAGS] [BRANCH_FLAGS] [--no-wait] [--wait-timeout-s S] [--detail summary|full] [--detached] [--isolated] [--profile L0..L2-Blind-Vault]`**
  - *Stage flags:* `--cmd 'BASH'`, `--stage ID=CMD`, `--stages-file stages.yaml`, `--gpus N`, `--topology SPEC` (`1+3`, `3+1`, `2+2`, `10+10`, `4gpu`, `cpu`), `--vendor nvidia|amd|rocm|tpu|cpu`, `--cpus C`, `--ram-mib M`, `--gpu-indices I,J`, `--quiet-host`, `--timeout-s S`, `--workspace DIR`, `--forbid-dirty-git`, `--eval-contract-id ID`.
  - *Branch flags:* `--from PARENT` (repeatable; `>=8`-char prefix ok), `--vs CTRL`, `--hyp HYP_ID`.
- **`ll wrap [--study-id ID] [BRANCH_FLAGS] [--run-dir DIR] [--metrics-file NAME] -- CMD [ARGS...]`** — Supervise shell command with tokens scrubbed.
- **`ll adopt <DIR|PID> [--study-id ID] [--run-dir DIR] [--exit-code N] [BRANCH_FLAGS]`** — Import directory or observe/finalize live PID.
- **`ll lineage [--study ID] [--affected-by PREFIX --defect-stage STAGE]`** — Topological table/JSON (`metric`, `Δmetric`, `metrics_by_stage`, blast radius).
- **`ll verdict ATTEMPT_ID [--study ID] --decision GO|PIVOT|KILL|INCONCLUSIVE --impl CLEAN|DEFECTIVE_IMPL|INERT_PATH|LEAKAGE_DETECTED --summary TEXT [--evidence REF]`** — 2-axis verdict (`PIVOT` avoids Kill-List; works on `FAILED` with non-`CLEAN` `--impl`).
- **`ll amend --study ID (--plan JSON | --protocol-file FILE) [--reason TEXT] [--expected-rev N] [--preview] [--detail summary|full]`** — Validate/commit queue or protocol changes (`>=8`-char prefixes ok).
- **`ll cancel TARGET [--study ID] [--reason TEXT] [--no-wait] [--wait-timeout-s S]`** — Cancel attempt/stage and wait for release (exits `1`/`504` on timeout).

## Daemons, Recovery & Onboarding
- **`ll serve` / `ll ui`** `[--state-dir DIR] [--volatile-demo] [--factory MOD:FN] [--host IP --port P --allow-loopback-http]`
- **`ll guide`** `[--json] [--skills] [--skill TOPIC] [--workspace DIR] [--role ROLE] [--generate DIR]`
- **`ll recover-local (--list | --all | INVOCATION) [--cancel]`**, **`ll verify-state`**, **`ll backup --to DIR`**, **`ll restore SNAP --to NEW_DIR`**, **`ll pipeline show|set|run`**, **`ll port-test`**, **`ll mcp`**.
