# LoopLab API Reference Map (Tier 2)

Compact, exact signature references for agents and developers. Load only the page
matching the transport or extension layer you are calling:

| Reference Document | Scope |
|---|---|
| [`cli.md`](cli.md) | Every `ll` (`python -m looplab`) command, flag, exit code, and environment variable (`LOOPLAB_METRICS_PATH`, `LOOPLAB_STATE_DIR`, `--topology`, `--from`, `--vs`, `PIVOT`). |
| [`python-sdk.md`](python-sdk.md) | In-process & HTTP `LoopLabClient`, `build_local_runtime`, `StageDAG`, `plan_multi_arm`/`submit_multi_arm`, `paired_bootstrap`/`paired_scoring`, `VerifiedCheckpointReceipt`, `ArtifactPinRegistry`. |
| [`http-and-mcp.md`](http-and-mcp.md) | Canonical `/v1/{start,submit,status,next,ack,finish}` JSON endpoints, UI/Knowledge/Approval routes, HTTP error codes (`400`..`503`), and stdlib JSON-RPC MCP tools (`ll mcp`). |
| [`ports-and-packs.md`](ports-and-packs.md) | The 8-Port SPI (`AuthorityStore`, `ArtifactStore`, `ComputeBackend`, `ResourceAllocator`, `IsolationProvider`, `KnowledgeStore`, `WaveExecutor`, `Publisher`), `entry_points`, and `ll port-test`. |

For task-oriented workflows and common recovery patterns, see [`../../skills/INDEX.md`](../../skills/INDEX.md) or run `ll guide --skills`.
