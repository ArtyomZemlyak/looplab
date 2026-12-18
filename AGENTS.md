# LoopLab Agent Onboarding (Tier-0 Router)

LoopLab is a transactional scientific execution and evidence authority. Load only
the playbook you need—never dump all skills or docs into context at once.

## 1. Check Live Daemon & Environment First
- Share `LOOPLAB_STATE_DIR` (Unix socket `$LOOPLAB_STATE_DIR/control.sock`) or
  `LOOPLAB_URL` + `LOOPLAB_OWNER_TOKEN` between daemon and CLI.
- Run `ll guide --json` to inspect live connection reachability, `skills_index`,
  `api_map`, and installed external domain packs.
- For CPU-only work, export `CUDA_VISIBLE_DEVICES=""`.

## 2. Core Invariants
1. **Metrics contract:** Managed stages write finite JSON numbers to
   `$LOOPLAB_METRICS_PATH` (or `$LOOPLAB_OUT_DIR/metrics.json`).
2. **Untouched user Git:** `ll run` / `ll submit` snapshot tracked and non-ignored
   files into a private workspace (skipping `.gitignore`, symlinks, and untracked
   secrets) without mutating your checkout.
3. **2-Axis Verdicts:** Separate scientific outcome (`GO`, `PIVOT`, `KILL`,
   `INCONCLUSIVE`) from implementation health (`CLEAN`, `DEFECTIVE_IMPL`,
   `INERT_PATH`, `LEAKAGE_DETECTED`). Use `--decision PIVOT --impl DEFECTIVE_IMPL`
   on broken/failed runs so a code bug never bans a valid hypothesis.
4. **Short prefixes:** Unique `>=8`-char attempt ID prefixes work across
   `ll wait`, `ll verdict`, `ll amend`, `ll cancel`, `ll lineage`, `--from`, `--vs`.

## 3. Progressive Knowledge Map
- **Scenario playbooks (Tier 1):** Read [`skills/INDEX.md`](skills/INDEX.md) or
  run `ll guide --skills`, then load one skill via `ll guide --skill <topic>`.
- **Exact signatures & wire contracts (Tier 2):** Read
  [`docs/api/INDEX.md`](docs/api/INDEX.md).
