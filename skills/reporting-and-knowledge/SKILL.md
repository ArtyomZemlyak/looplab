---
name: reporting-and-knowledge
description: Write clear 4-step cold-context experiment reports, render 300-DPI mechanism figures, fold machine proofs, publish via outbox, and query the KG.
roles: [driver, reviewer, analyst, publisher]
---

# Clear Experiment Reporting, Outbox Publication & Knowledge Graph

## 1. When to Use
Load this skill when summarizing experimental findings for humans or team wikis,
preparing human-approved publication drafts (`PublicationOutbox` /
`PublicationBundleCoordinator`), chaining accepted cycle registries
(`RegistryJournal`), updating bounded workspace memory (`update_memory`), or
querying cross-domain lessons and problems in the Knowledge Graph.

## 2. Canonical Structure & Recipes

### Mandatory 4-Step Cold-Context Narrative (Every Experiment / Change)
Write main prose in plain, natural language for a colleague who does **not** hold
model code in front of them:
1. **Why we ran this (Problem & Baseline Gap):** State the concrete user failure
   mode or metric gap we set out to fix (with baseline numbers). Never skip "why".
2. **How this component worked before (Zero-Assumption Context):** In 1–2 plain
   sentences, remind the reader what parts make up the module being modified before
   describing any change.
3. **What we changed step-by-step (Mechanism & Concrete Example):** Full, clear
   sentences explaining where the new signal comes from, which score/probability it
   adjusts, and how that behaves on a concrete real-world example—no cryptic
   internal nicknames or compressed jargon strings.
4. **What happened in practice & Decision:** Exact paired metric shifts (with
   confidence intervals and latency impact) vs the active anchor, plus an explicit
   verdict (`GO` / `PIVOT` / `KILL`).

### Fold Machine Audit Proofs Out of Main Prose
Never dump 64-character SHA-256 digests, raw `.pt`/`.json` filenames, or internal
directory paths into main paragraphs. Place machine proofs inside a collapsed
`<details><summary>Technical Receipt & Audit Proofs</summary>...</details>` block
(or `expand` macro) at the bottom of the card.

### Scientific Visuals Only (300-DPI SVG -> PNG, Never "Text Slides")
- Include **only** (a) architectural/mechanism data-flow diagrams and (b) plots of
  real measured data (bootstrap CIs, calibration curves, latency distributions).
- Never render presentation "text slides" as images. Verify every PNG with
  `PIL.Image.open(p).verify()` + reopen `load()` at 300 DPI before upload.

### Multi-Mirror Outbox Publication & Bounded Memory (`looplab.packs.publish`)
```python
from looplab.packs.publish import (
    PublicationBundleCoordinator, RegistryJournal, publication_draft, update_memory,
)

# CAS-checked <= 12,000 UTF-8 byte active memory update with automatic journal/ backup
new_sha = update_memory(current_md_path, "Active anchor: arm_b (+0.42 pp).", expected_digest=old_sha)
```

## 3. Invariants & Guardrails
- **Two-factor publication safety:** `PublicationOutbox` requires owner approval bound
  to the exact content SHA-256, records durable `write_intent` before network I/O,
  and reconciles crashes via causal action markers without duplicate page creation.
- **Separate comparison anchor vs wiki parent:** `publication_draft()` validates
  that the scientific comparison anchor (`parent_anchor == approved_anchor`) and
  the target document tree route (`expected_parent_id == routes[kind]`) both match.
- **Pre-retrieval ACL Knowledge Graph:** `SQLiteKnowledgeStore` filters namespace
  and sensitivity ACLs *before* FTS5 ranking so restricted entities never leak.

## 4. Common Pitfalls & Recovery
- **`RegistryConflict: current.md changed since it was read`:** Re-read the target
  file, merge any concurrent edits without dropping unrelated notes, recompute its
  SHA-256, and retry `update_memory`.
- **`PARTIAL_OBLIGATIONS` on `PublicationBundleCoordinator.settle`:** The primary
  page published cleanly, and `settle()` saved its receipt; fix the failing mirror
  or attachment callback and call `settle()` again with the same `ActionKey` to
  resume only the unfinished post-publish steps.

## 5. Related API References
- `PublicationBundleCoordinator`, `RegistryJournal`, `update_memory`: [`docs/api/python-sdk.md`](../../docs/api/python-sdk.md)
- Knowledge & Approval HTTP endpoints: [`docs/api/http-and-mcp.md`](../../docs/api/http-and-mcp.md)
