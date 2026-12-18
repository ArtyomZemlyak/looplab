# LoopLab Agentic Skills Index (Tier-0 Router)

Select **only** the skill matching your current task (`ll guide --skill <topic>`):

| Topic (`--skill <topic>`) | When to load |
|---|---|
| [`quickstart-and-adopt`](quickstart-and-adopt/SKILL.md) | Starting a daemon/study, running first CPU/GPU `ll run`, wrapping raw shell (`ll wrap`), or adopting an existing directory/PID (`ll adopt`). |
| [`compute-topologies`](compute-topologies/SKILL.md) | Requesting heterogeneous/split GPU gangs (`1+3`, `3+1`, `2+2`, `10+10`), CPU/ROCm/TPU resources, Slurm/K8s/Ray/SSH adapters, or auditing GPU SM%/VRAM efficiency. |
| [`multi-arm-branching`](multi-arm-branching/SKILL.md) | Designing `anchor -> spoke -> stack` studies (`--from`, `--vs`, `--hyp`), compiling `1..N` multi-arm DAGs (`multi_arm`), or steering queues (`ll amend --plan`). |
| [`debugging-and-recovery`](debugging-and-recovery/SKILL.md) | Diagnosing failed stages (`log_tail`), cancelling live runs (`ll cancel`), reconciling crashed daemons (`ll recover-local`), or running `verify-state`/`backup`/`restore`. |
| [`evaluation-and-verdicts`](evaluation-and-verdicts/SKILL.md) | Recording 2-axis verdicts (`GO`, `PIVOT`, `KILL`, `INCONCLUSIVE`), scoring failed runs honestly, running cluster-paired bootstrap, or operating `ProtectedVault` alpha waves. |
| [`reporting-and-knowledge`](reporting-and-knowledge/SKILL.md) | Writing 4-step cold-context experiment reports, rendering 300-DPI mechanism diagrams, folding machine proofs, publishing via `PublicationOutbox`, or querying the KG. |
| [`writing-domain-packs`](writing-domain-packs/SKILL.md) | Packaging domain logic outside LoopLab core via `.looplab/skills/`, `entry_points["looplab.packs"]`, `entry_points["looplab.skills"]`, `--factory`, and `ll port-test`. |

For exact CLI flags, Python SDK classes, HTTP/MCP schemas, and 8-Port SPI signatures, open [`docs/api/INDEX.md`](../docs/api/INDEX.md).
