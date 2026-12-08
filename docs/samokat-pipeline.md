# Unified-OneRec server pipeline

Build a `LocalRuntime` with `looplab.packs.samokat_ut1.composition.build_runtime`.
Select the study IDs, configure `Services` directly or provide a callable that
receives the runtime, and open the selected studies using `heavy-gpu-ddp`.
The pack binds its installed blade runners when the runtime opens. The local
authority freezes their versions at study creation or explicit preset amendment.
For a persisted study pinned to an earlier pack, apply a new protocol revision
with the preset to adopt the current blade version. Serve an installed factory
returning this runtime with `ll ui --factory module:callable`.

## ML and evaluation

Supply the pinned ML checkout, stage commands and trusted CPU evidence reader.
The guard issues a native `blade_verdict` before accelerator placement. Claim
with `ll next STUDY --claim --kinds blade_verdict`, run the pinned CPU preflight,
persist traces under the frozen input digest, and acknowledge with that digest.
The verifier independently loads that evidence. Configure the trusted
`BLADE_RECEIPT` verifier for built-in gates too. After acceptance, resubmit the
identical experiment with a new command key.

Use the supplied 0.7M and 7M definitions and the declared H200 resource shapes
with the LoopLab allocator. Open score-only evaluation resolves a settled
producer's verified prediction manifest. Configure the evaluator command via
`open_evaluators={"contract:<id>": (<pinned argv>, ...)}`. A fullstate changeover
requires byte readback, all-rank restore evidence and verified release of the
prior attempt. Use separate physical release digests for confirmatory validation
and final NEW19 evaluation, and follow the [protected scoring procedure](operator-guide.md#protected-scoring).

## Review and research

Bind `Services.redteam` to `ReviewQueue.runner(freeze)`. The dispatcher offers
a durable queue entry at `0 */8 * * *` UTC. To offer a missed slot explicitly,
supply its UTC epoch minute as `window` in the input JSON and invoke
`ll pipeline --study-id STUDY run ut1-redteam --action-id ACTION --request @slot.json`.
The worker claims the queue entry, runs `RedTeam.run` with the configured wave
executor and current scoped claim, then records the verified archive or backfill
state. Each of two rounds requires three Sol reviews and one Kimi review before
Carbon arbitration. Configure the actual model IDs, launcher digests, device
isolation receipts and archive storage at deployment.

Bind `Services.literature` to `literature_runner` with trusted candidate material,
primary-source fetch, a current kill-list reader and artifact storage. Trigger
`ut1-deep-research` through the same manual pipeline command. Verify the source
and its exact contents before accepting a candidate.

## Reporting and accepted registries

Use `ReportRunner` as `Services.reporting`. Supply a renderer, scoped artifact
writer, validator and approved page routes. Use `validate_xhtml`,
`render_passport` and `render_diagram` with the installation's pinned reporting
tools. Trigger `ut1-reporting` through the manual pipeline command. The runner
checks the local comparison anchor and queues an immutable preview for approval.
Configure `publisher_factory` with the runtime's outbox and artifact store for
Confluence delivery. The connector checks direct parent, current version and
content readback. Verify attachments and each mirror independently.

Attach one `RegistryJournal` per selected study using `registries`. Use
`RegistryJournal.accept` after verifying the archive, source bundle and
publication readback. Accepted changes replay into the runtime's knowledge graph
on restart and appear under `UT1Bug`, `UT1ProvenProblem`, `UT1KillList` and
`UT1Hypothesis`. Exact active kill-list fingerprints with a matching scope hold
accelerator admission against the current accepted journal head. Keep ordinary
registry text and ambiguous overlap determinations in the review workflow.

Update the managed memory block with `update_memory`. It verifies the prior
digest, saves the previous bytes in `journal/` and caps the complete file at
12,000 UTF-8 bytes.
