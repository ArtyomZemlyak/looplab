---
name: debugging-and-recovery
description: Inspect failed stage logs, cancel runaway process trees, reconcile orphaned local executions, and verify/backup SQLite state.
roles: [driver, operator]
---

# Debugging, Cancellation & Crash Recovery

## 1. When to Use
Load this skill when a stage exits non-zero (`FAILED` / `CRASHED`), when stopping
a queued or `RUNNING` GPU/CPU job (`ll cancel`), when recovering after a daemon
`SIGKILL` or power loss (`ll recover-local`), when encountering `409` / `423` /
`503` protocol errors, or when running `ll verify-state`, `ll backup`, and
`ll restore`.

## 2. Canonical Commands & Recipes

### Diagnose a Failed Stage & Record a Clean Pivot
```bash
# Managed runs return per-stage exit_code, log_path, and last 20 lines in log_tail
ll status s1 --detail full | python3 -m json.tool

# Record an implementation defect on the FAILED attempt so lineage stays audited
ll verdict <failed_prefix> --study s1 --decision PIVOT --impl DEFECTIVE_IMPL \
  --summary "OOM in validation batching; reducing eval micro-batch size"
```

### Cancel a Queued, Parked, or Live Running Attempt / Stage
```bash
# Sends cooperative cancel -> SIGTERM -> subreaper descendant SIGKILL and waits for GPU release
ll cancel <attempt_prefix_or_invocation_key> --study s1 --reason "Divergent loss at step 400"

#Note: ll cancel preserves the study's global protocol reason while recording the per-attempt cancel reason.
```

### Reconcile Orphaned Local Processes (Daemon Stopped)
```bash
# List unfinished local stage invocations and PIDs while ll serve / ll ui is stopped
ll recover-local --state-dir "$LOOPLAB_STATE_DIR" --list

# Reconcile finished runs or terminate (--cancel) surviving detached sessions and free GPU leases
ll recover-local --state-dir "$LOOPLAB_STATE_DIR" --all --cancel
```

### Online SQLite Verification, Durable Backup & Fenced Restore
```bash
# Read-only private-snapshot quick_check across authority, allocator, blades, and mlflow_spool
ll verify-state --state-dir "$LOOPLAB_STATE_DIR"

# Export closed, SHA-256 verified journal archive (excludes private vault secrets)
ll backup --state-dir "$LOOPLAB_STATE_DIR" --to /durable/backups/looplab --keep-last 5

# Restore into a fresh local directory (mints new store_incarnation_id + requires reconciliation)
ll restore /durable/backups/looplab --to /local/looplab-restored
```

## 3. Invariants & Guardrails
- **Subreaper + custody-token process tree termination:** `LocalProcessBackend`
  tracks detached `setsid()` grandchildren via `PR_SET_CHILD_SUBREAPER`, persisted
  `.detached` PID birth timestamps, and an unforgeable custody environment token,
  killing descendants before reaping the supervisor so zero orphan processes leak.
- **Crash-persistent isolation boundaries:** `ProfileIsolationProvider` persists
  boundary metadata under `<state_dir>/.boundaries/`, allowing post-restart
  `destroy()` teardown without leaking temporary sandboxes.
- **Retryable errors never poison idempotency keys:** Transient `423 RESOURCE_BUSY`
  or `503` lock errors with `retryable=True` are not persisted in
  `command_receipts`, so retrying with the exact same `idempotency_key` succeeds.
- **Cancellation honesty:** `ll cancel` retries transient `PROTOCOL_REV_CONFLICT`
  races automatically and exits `1` (`504`) if physical termination is not
  confirmed within `--wait-timeout-s`.

## 4. Common Pitfalls & Recovery
- **`423 RESOURCE_BUSY: Another LoopLab listener or recovery command holds ...`:**
  Stop the running `ll serve` / `ll ui` daemon before invoking `ll recover-local`
  on the same `--state-dir`.
- **`503 EXECUTION_UNKNOWN`:** Never blindly resubmit with a new key while a
  stage is `UNKNOWN` (its GPUs remain held in `UNKNOWN_HELD` to prevent double
  allocation). Run `ll recover-local` or let the active supervisor finish
  reconciling the invocation first.
- **`409 IDEMPOTENCY_PAYLOAD_MISMATCH`:** You reused an `--idempotency-key` with
  modified arguments or source bytes. Omit `--idempotency-key` (or mint a new
  key) whenever changing payload parameters.

## 5. Related API References
- Recovery & cancellation CLI flags: [`docs/api/cli.md`](../../docs/api/cli.md)
- HTTP error taxonomy (`400`..`503`): [`docs/api/http-and-mcp.md`](../../docs/api/http-and-mcp.md)
