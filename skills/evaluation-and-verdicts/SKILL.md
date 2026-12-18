---
name: evaluation-and-verdicts
description: Record 2-axis scientific vs implementation verdicts (including PIVOT on failed runs), compute cluster-paired bootstrap CIs, and run protected holdout waves.
roles: [driver, reviewer, analyst]
---

# Evaluation, 2-Axis Verdicts & Statistical Rigor

## 1. When to Use
Load this skill when assessing completed or failed attempts (`ll verdict`),
distinguishing genuine hypothesis refutations (`KILL`) from code/hyperparameter
pivots (`PIVOT`), running cluster-resampled paired bootstrap comparisons,
re-scoring frozen predictions (`kind="eval"`), or operating confirmatory
`ProtectedVault` + `AlphaSpendingLedger` waves.

## 2. Canonical Commands & Recipes

### The 2-Axis Verdict Matrix (`ll verdict`)
```bash
# 1. Clean win -> GO (counts toward clean_wins_since_anchor for stacking)
ll verdict a1b2c3d4 --study s1 --decision GO --impl CLEAN \
  --summary "Beats control by +0.42 pp (95% CI [+0.19, +0.65]), latency neutral"

# 2. Clean negative result -> KILL (strikes scoped design fingerprint on Kill-List!)
ll verdict b2c3d4e5 --study s1 --decision KILL --impl CLEAN \
  --summary "Clean run regressed primary endpoint by -0.31 pp; hypothesis refuted"

# 3. Tactical pivot (promising mechanism, needs tuning) -> PIVOT + CLEAN
ll verdict c3d4e5f6 --study s1 --decision PIVOT --impl CLEAN \
  --summary "Gain on tail cohort (+0.55 pp) offset by head weight; pivot to gated mix"

# 4. Broken / crashed / OOM / buggy run -> PIVOT + DEFECTIVE_IMPL (works on FAILED/CRASHED/CANCELLED!)
ll verdict d4e5f6a7 --study s1 --decision PIVOT --impl DEFECTIVE_IMPL \
  --summary "Gradient explosion due to missing norm clip; hypothesis remains untested"
```

### Cluster-Paired Bootstrap & Multi-Slice Scoring (`looplab.packs.trust`)
```python
from looplab.packs.trust import paired_bootstrap, paired_scoring

# Direct cluster-resampled 95% CI (resamples whole user/entity clusters, row-weighted mean)
ci = paired_bootstrap(treatment_scores, control_scores, clusters=entity_ids, replicates=2500, seed=42)
# ci.delta, ci.lower, ci.upper

# Multi-slice row-aligned paired evaluation
results = paired_scoring(control_rows, treatment_rows, seed=42, replicates=2500)
```

### Score-Only Re-Evaluation Without Re-Training (`kind="eval"`)
```bash
ll submit --study-id s1 --stages-file score_only.yaml --request '{
  "kind": "eval",
  "payload": {
    "attempt_id": "rescore-01",
    "parent_attempt_id": "<full_parent_attempt_id>",
    "eval_contract_id": "val_v2"
  }
}'
```

### Blast-Radius Audit After Discovering a Data or Metric Bug
```bash
ll lineage --study s1 --affected-by a1b2c3d4 --defect-stage metric_code
```

## 3. Invariants & Guardrails
- **`KILL` requires `CLEAN`:** LoopLab forbids `--decision GO` or `--decision KILL`
  when `--impl` is `DEFECTIVE_IMPL`, `INERT_PATH`, or `LEAKAGE_DETECTED`. A buggy
  implementation records `DirectionAssessment.UNTESTED_DUE_TO_IMPL` and never
  poisons the hypothesis `Kill-List`.
- **Honest `PIVOT` projection:** `--decision PIVOT` stores `scientific_assessment="INCONCLUSIVE"`
  with `tactical_decision="PIVOT"` in the attempt plan, returning `"decision": "PIVOT"`
  in the receipt and projecting `PIVOT` directly in `ll lineage`.
- **Pre-read ticket burn:** In `ProtectedVault`, confirmatory wave tickets burn
  durably *before* reading holdout labels and pair with `AlphaSpendingLedger`
  (Holm-Bonferroni family control + one-shot `FINAL_LOCKBOX`).

## 4. Common Pitfalls & Recovery
- **Passing `--decision KILL --impl DEFECTIVE_IMPL`:** Rejected by design—use
  `--decision PIVOT --impl DEFECTIVE_IMPL` (or `INCONCLUSIVE`) so you can fix the
  code defect and re-test the same design fingerprint.
- **Unresolved paired comparison obligation:** If a blocking `paired_comparison`
  obligation is pending on an attempt, settle it (`ll next` / `ll ack`) before
  issuing a manual `ll verdict`.

## 5. Related API References
- `ll verdict` & `ll lineage` flags: [`docs/api/cli.md`](../../docs/api/cli.md)
- `paired_bootstrap`, `paired_scoring`, `AlphaSpendingLedger`: [`docs/api/python-sdk.md`](../../docs/api/python-sdk.md)
