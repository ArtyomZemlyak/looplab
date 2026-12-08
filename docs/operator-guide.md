# Operator guide

Start with the [CPU quickstart](../README.md). Use `ll serve` for the protocol
API and `ll ui` for the same API plus the dashboard and Director. Desktop
browsers need loopback HTTPS. Point CLI clients to the listener using
`LOOPLAB_SOCKET` or `LOOPLAB_URL`. Configure trusted agent executables with
`ll serve --agent-registry /path/to/owner-backends.yaml`.
The installed protocol metadata advertises `looplab/v2`. HTTP command
endpoints retain their `/v1/` transport prefix.

| Task | Command |
| --- | --- |
| Read the installed guide | `ll guide` |
| Start, submit, acknowledge or finish | `ll start --request @request.json` and the corresponding `submit`, `ack` and `finish` verbs |
| Inspect a study | `ll status study-id --detail full --json` |
| Claim an obligation | `ll next study-id --claim` |
| Wait for settlement | `ll wait target-id --timeout-s 120` |
| Submit and wait for managed stages | `ll run --study-id study-id --stages-file stages.yaml` |
| Run a local Stage DAG outside the study ledger | `ll run --study-id study-id --detached --stages-file stages.yaml` |
| Observe a shell command or adopt existing work | `ll wrap -- bash run.sh` or `ll adopt /path/to/output` |
| Inspect pinned blades on the dashboard | `ll pipeline --study-id study-id show` |
| Run an enabled manual blade on the dashboard | `ll pipeline --study-id study-id run blade-id --action-id action-1 --request @inputs.json` |
| Test a built-in port adapter | `ll port-test authority sqlite` |
| Serve the installed tool surface over stdio | `ll mcp` |

Keep the exact body, idempotency key, protocol revision, driver term and
invocation identity with recovery evidence. A lost reply can be replayed with
the same body and key. To reconcile a specific local invocation with the
listener stopped, use `ll recover-local INVOCATION`. Add `--cancel` to request
termination before reconciliation. The supervisor releases custody after
verifying physical exit. Score-only work can be submitted as `kind=eval` with
a settled producer and verified prediction artifacts.

## Protected scoring

Configure `verify_protected` at the service composition root and run the
protected vault and scorer in a separate trusted deployment. Use a single
durable vault ledger for each physical release, with authorization for admission,
scoring, invalidation and disclosure. Initialize once with `create=True` and
reopen the existing ledger subsequently. Bind the registration lookup to the
authority incarnation, for example with `KernelService.protected_registered`
and a scoped `protected:verify` principal.

Submit the signed admission with frozen predictions under the protected
contract. The authority registers public inputs without creating local compute,
budget, progress or publication effects. The vault requires all confirmatory
slots to be registered before reading, and commits each one-shot burn before
calling the scorer. Interrupted tickets remain spent. An authorized operator
can invalidate an unusable registered slot. After every slot is scored or
invalidated, write the resulting artifact and submit its signed receipt with
`submit(kind=protected_disclosure)`. `wait` settles that target once the
authority accepts the disclosure.

Public event cursors are contiguous within each namespace. Keep public cursors
separate from raw operator export positions. When upgrading an existing schema,
bootstrap translates local knowledge and supervisor checkpoints. External feed
consumers with pre-upgrade checkpoints should replay the public feed from zero
and deduplicate by event ID.

## Publication

Approve the exact preview through the dashboard. Delivery checks the scoped
target and base version, and confirms the published bytes and direct parent
through readback. After a worker dies, the local outbox recovers by readback
under its writer lock. If the destination is missing or still has the approved
base version, the job remains `UNKNOWN` for investigation. Keep the outbox and
its lock on a shared local filesystem for workers using the same state directory.
