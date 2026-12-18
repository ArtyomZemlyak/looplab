---
name: multi-arm-branching
description: Design anchor-spoke-stack lineages, run 1..N multi-arm waves, and steer live queues with previewed amendments.
roles: [driver, operator, architect, analyst]
---

# Multi-Arm Branching, Lineage & Queue Steering

## 1. When to Use
Load this skill when running controlled ablations (`anchor -> spoke -> stack`),
linking child experiments to parent baselines (`--from`, `--vs`, `--hyp`),
submitting `1..N` multi-arm waves via `looplab.runtime.multi_arm`, or dynamically
parking, resuming, reprioritizing, and superseding queued branches via `ll amend`.

## 2. Canonical Commands & Recipes

### Anchor -> Spoke -> Stack Workflow
```bash
# 1. Run baseline anchor
ll run --study-id s1 --cmd 'python3 train.py --arch base'
# Suppose lineage shows anchor ID prefix 9a11bc02

# 2. Pin anchor in study strategy (optional; single exploratory contract auto-infers fast_contract_id)
ll amend --study s1 --reason "Pin baseline anchor" \
  --plan '{"strategy": {"mode": "anchor_spoke_stack", "anchor_attempt_id": "9a11bc02", "min_clean_wins_to_stack": 2}}'

# 3. Launch parallel spokes derived from anchor and compared against anchor
ll run --study-id s1 --from 9a11bc02 --vs 9a11bc02 --no-wait --cmd 'python3 train.py --lr 3e-4'
ll run --study-id s1 --from 9a11bc02 --vs 9a11bc02 --no-wait --cmd 'python3 train.py --wd 0.05'

# 4. Inspect topological table, metric values, Δmetric, and READY TO STACK flag
ll lineage --study s1

# 5. Stack two clean GO winners (multi-parent merge)
ll run --study-id s1 --from <spoke1_prefix> --from <spoke2_prefix> --vs 9a11bc02 \
  --cmd 'python3 train.py --lr 3e-4 --wd 0.05'
```

### Compile & Submit `1..N` Multi-Arm Recipes (`looplab.runtime.multi_arm`)
```python
from pathlib import Path
from looplab.clients.cli import client_from_environment
from looplab.runtime.multi_arm import plan_multi_arm, submit_multi_arm

recipe = {
    "study_id": "s1",
    "eval_contract_id": "val_open",
    "common": {"argv": ["python3", "train.py", "--steps", "2000"], "control_exp_id": "9a11bc02..."},
    "arms": [
        {"arm_id": "arm_small", "topology": "1gpu", "overrides": {"--hidden": 256}},
        {"arm_id": "arm_large", "topology": "3gpu", "overrides": {"--hidden": 1024}},
    ],
}
plans = plan_multi_arm(recipe)  # pure validation, 0 daemon writes
replies = submit_multi_arm(client_from_environment(), recipe, workspace=Path.cwd())
```

### Safe Queue Steering with Validated `--preview`
```bash
# Dry-run validation against live study state (resolves >=8-char prefixes, fails on bad states)
ll amend --study s1 --preview \
  --plan '{"attempts": {"b4f019aa": {"action": "park"}, "c8d120ef": {"action": "reprioritize", "priority": 500}}}'

# Commit compact amendment (<2 KB output; add --detail full only if blade_manifests are needed)
ll amend --study s1 --reason "Prioritize low-latency spoke" \
  --plan '{"attempts": {"b4f019aa": {"action": "park"}, "c8d120ef": {"action": "reprioritize", "priority": 500}}}'
```

## 3. Invariants & Guardrails
- **Multi-stage DAG metric preservation:** Every stage in a DAG persists its own
  `StageRun.metrics` (projected in `ll lineage` as `metrics_by_stage`). Downstream
  `score`/`postprocess` leaves supersede upstream `fit` stages; concurrent peer
  leaves resolve `attempt.metrics` deterministically by the contract's `endpoint`
  and `direction` rather than wall-clock exit races.
- **Prepared card parent binding:** When a card (`kind="card"`, `prepared=True`)
  freezes `depends_on.parent_attempt_ids`, submitting an experiment with `--hyp`
  automatically inherits those parents—do not pass conflicting `--from` flags.
- **Draining guard:** `ll finish --intent complete` refuses to drain while parked
  `READY` attempts remain unresolved; `resume`, `supersede`, or `cancel` them first.

## 4. Common Pitfalls & Recovery
- **`Attempt parents differ from the frozen card` (`409`):** Omit `--from` when
  using `--hyp <HYP_ID>` so the attempt inherits the card's declared parents, or
  submit a fresh card matching the new parent lineage.
- **`Only unstarted attempts may change` (`409`):** `park`, `resume`,
  `reprioritize`, and `supersede` apply only to `READY` attempts. To stop an
  already `RUNNING` attempt, use `ll cancel <attempt_prefix> --study <ID>`.

## 5. Related API References
- CLI branching & amendment flags: [`docs/api/cli.md`](../../docs/api/cli.md)
- `plan_multi_arm` & `submit_multi_arm` SDK: [`docs/api/python-sdk.md`](../../docs/api/python-sdk.md)
