---
name: looplab-operator
description: Operate a LoopLab 2.0 study via the authority and its CPU-safe local CLI.
---

Use `ll guide` and the repository's [operator guide](../../docs/operator-guide.md).
Read `ll status STUDY` (capped at `<= 2,048` UTF-8 bytes) before submitting work.
Use `ll ui` when operating `ll pipeline` shelves, manual blade runs, or human
approval queues. Keep the exact action key, request body, `protocol_rev`,
`driver_term`, `claim_rev`, and invocation identity with recovery evidence. For
multi-minute or multi-hour obligations, pass `--lease-ttl-s` on `ll next --claim`
and renew active leases with `--renew-obligation-id` and `--claim-rev` before
expiry. Reconcile interrupted local stages with the listener stopped via
`ll recover-local INVOCATION [--cancel]`. Use the
[pack guide](../../docs/packs-and-plugins.md) and
[Unified-OneRec guide](../../docs/samokat-pipeline.md) when operating an opt-in
server pack.
