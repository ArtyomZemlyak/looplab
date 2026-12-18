---
name: quickstart-and-adopt
description: Start a LoopLab daemon and study, run managed stages, wrap shell probes, or adopt existing directories and live PIDs.
roles: [driver, operator, analyst]
---

# Quickstart, Managed Runs, Wrapping & Adoption

## 1. When to Use
Load this skill when bootstrapping a new LoopLab state directory, creating your
first study with an exploratory evaluation contract, running CPU/GPU stages via
`ll run`, wrapping ad-hoc shell scripts via `ll wrap`, or importing pre-existing
training directories and live unmanaged PIDs via `ll adopt`.

## 2. Canonical Commands & Recipes

### Start a Local Daemon & Create a Study
```bash
export LOOPLAB_STATE_DIR="$PWD/.looplab"
# Durable local disk: omit --volatile-demo. Container overlayfs: export LOOPLAB_ALLOW_OVERLAY_LOCAL=1
ll serve --state-dir "$LOOPLAB_STATE_DIR" --volatile-demo &

ll start --request '{
  "create_spec": {"study_id": "tabular-exp", "task_key": "classification"},
  "domain": "tabular",
  "protocol": {
    "eval_contracts": [{
      "eval_contract_id": "val_auc",
      "closure_sha256": "open-val-v1",
      "release_id": "dev_split",
      "endpoint": "roc_auc",
      "direction": "max"
    }]
  }
}'
```

### Run a Managed Stage (`STAGED_VERIFIED`; `UNVERIFIED_SELF_REPORTED` unless scored by an evaluator)
```bash
# Single inline stage writing JSON metrics to $LOOPLAB_METRICS_PATH
ll run --study-id tabular-exp --cpus 4 --ram-mib 8192 \
  --cmd 'python3 train.py --out "$LOOPLAB_METRICS_PATH"'

# Multi-stage chain (prep -> train -> eval) or YAML manifest
ll run --study-id tabular-exp \
  --stage 'prep=python3 prep.py --out "$LOOPLAB_OUT_DIR/data.npz"' \
  --cmd 'python3 train.py --metrics "$LOOPLAB_METRICS_PATH"'

ll run --study-id tabular-exp --stages-file stages.yaml --no-wait
ll wait <8-char-attempt-prefix>
```

### Wrap a Raw Shell Probe (`WRAPPED_OBSERVED`, `UNVERIFIED_SELF_REPORTED`)
```bash
ll wrap --study-id tabular-exp -- bash scripts/probe_baseline.sh
```

### Adopt a Past Directory or Live Unmanaged PID (`UNMANAGED_ADOPTED`)
```bash
# Import a completed run directory (reads metrics.json / PROGRESS.json + artifacts/)
ll adopt /path/to/completed_run --study-id tabular-exp

# Observe a currently running external PID, then finalize after it exits
ll adopt 48219 --run-dir /path/to/live_run --study-id tabular-exp
# ...after PID 48219 finishes...
ll adopt 48219 --exit-code 0 --study-id tabular-exp
```

### Close the Study Cleanly
```bash
ll finish tabular-exp --intent complete --summary "Baseline and tuned arms evaluated" \
  --findings '[{"text": "Gradient boosting improved roc_auc by +0.031"}]'
```

## 3. Invariants & Guardrails
- **Metrics contract:** Managed stages must write a flat JSON object of finite
  numbers (no `NaN`/`Inf`) to `$LOOPLAB_METRICS_PATH` (or `$LOOPLAB_OUT_DIR/metrics.json`).
- **Source hygiene:** `ll run` and `ll submit` snapshot your project directory
  outside `.git` and `.venv`, automatically skipping `.gitignore` entries,
  symbolic links, and untracked secret files (`.env`, `*.pem`, `*.key`, `id_rsa`).
- **Honest provenance:** `ll wrap` and `ll adopt` never fabricate `VALID_OBSERVED`
  status—their metrics remain `UNVERIFIED_SELF_REPORTED` unless independently
  rescored by a managed `score` stage (`kind="eval"`).
- **Credential scrubbing:** `ll wrap` unsets `LOOPLAB_OWNER_TOKEN`,
  `LOOPLAB_WORKER_TOKEN`, and `LOOPLAB_SOCKET` in the child environment.

## 4. Common Pitfalls & Recovery
- **`Authority filesystem refused (overlay / tmpfs)`:** Authority SQLite rejects
  volatile/FUSE mounts by default. Use a persistent local disk, pass
  `--volatile-demo` for disposable demos, or set `LOOPLAB_ALLOW_OVERLAY_LOCAL=1`
  inside Docker overlayfs containers paired with `ll backup --to <DURABLE_DIR>`.
- **Running from `/tmp` or `$HOME`:** LoopLab refuses to snapshot shared root
  directories by default; `cd` into your project checkout or pass
  `--workspace /path/to/project`.
- **`ll adopt` after `ll amend`:** Live PID observations bind `(study_id, contract, pid_identity)`
  and survive intermediate queue or budget amendments cleanly.

## 5. Related API References
- CLI flags & environment variables: [`docs/api/cli.md`](../../docs/api/cli.md)
- Python `LoopLabClient` & `StageDAG`: [`docs/api/python-sdk.md`](../../docs/api/python-sdk.md)
