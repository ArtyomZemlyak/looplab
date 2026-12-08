# Operator guide

Use the CPU quickstart in the repository README and `ll guide` from the
installed package. Inspect `ll status` before submitting work. Keep an
idempotency key and the exact submitted body, the protocol revision, driver
term and invocation identity with recovery evidence.

Use `ll wait` or the SDK for settlement. Recover an uncertain process through
its saved invocation and execution fence. Let the supervisor release custody
after termination is verified.

Protected evaluation registers only frozen metadata with the authority.
Keep the scoring ledger and results private in the trusted scorer deployment.
Use explicit vault initialization for a new ledger. Reopening requires the
existing ledger so a missing file cannot reset a consumed ticket.
Submit the signed disclosure through `submit(kind=protected_disclosure)` after
owner authorization. A consumed or interrupted ticket stays spent.

For Confluence, approve the exact preview and read back the delivered version.
An `UNKNOWN` publication may be reconciled by reading the remote page. If
readback shows the old version or no page, the outbox holds the uncertain write
for investigation.
