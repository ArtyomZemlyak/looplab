# Unified-OneRec server pipeline

Use `looplab.packs.samokat_ut1.composition.build_runtime` with a set of
explicit study IDs and the `heavy-gpu-ddp` preset. Supply `Services` with
trusted hooks for CPU evidence and the background runners. The composition
routes the pack's guard receipt to `guard_verifier(services)`. Supply the
installation's trusted built-in `BLADE_RECEIPT` verifier for the guards
enabled by the same preset. The CPU worker claims the blocker with `next`, resolves the frozen
stage input digest, persists the CPU traces, and acknowledges the claim with
that digest. After an accepted receipt, resubmit the same payload with a new
command key.

## ML and evaluation

The pinned ML checkout provides build, training, prediction and scoring commands.
The pack makes the 0.7M and 7M presets, resource shapes, guard coverage and score
cohorts explicit. Use the existing allocator and supervisor for custody.
The scheduling policy can leave an available pair free for a pending
four-rank job. It treats only admitted jobs as ready. Score-only uses a settled
parent attempt and the producer's prediction manifest, with an explicit
`open_evaluators={"contract:<id>": (<pinned argv>, ...)}` configuration. A fullstate changeover requires checked
bytes, all-rank restore evidence and confirmed release of the original attempt.
Keep promotion and hashing outside the accelerator grant path.

The holdout service mints a slot ticket for verified frozen inputs and a
physical release. Pin `val_confirm` and the final `NEW19` bundle to separate
release digests. The protected scorer persists the burn before reading labels.
Keep result bytes private until explicit owner-authorized disclosure.

## Research and publication

Wire the cron blade to `ReviewQueue.offer` using the frozen research snapshot.
The review worker claims a cycle, runs `RedTeam.run` through the wave adapter,
and records the verified archive or backfill status. The Red-Team cadence is `0 */8 * * *` UTC. Each of two rounds uses three Sol
reviewers and one Kimi reviewer, followed by Carbon after all four verified
receipts. Configure the actual launcher digests and evidence verifier at
deployment. Store archive objects and the cycle manifest before accepting the
bundle. Verify primary sources and compare the candidate against the current
kill-list head again before GPU admission.

Use `render_passport`, `render_diagram` and `validate_xhtml` with the pinned
reporting tools. Install the optional `reporting` dependencies for PNG checks.
Bind the local comparison anchor and Confluence direct parent independently.
Approve the exact preview through the publication outbox. Confirm page state
and attachments with Confluence and verify each mirror independently.
Apply accepted cycle deltas with the expected journal head and update memory
through compare-and-swap on the managed block. The previous bytes go to
`journal/` before replacement, with a 12,000-byte limit on the complete file.
