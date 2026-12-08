# LoopLab 2.0 repository

Use `ll guide` and the [operator guide](docs/operator-guide.md) for the installed
CLI. See [Architecture 92](docs/92-looplab-2-master-architecture-2026-12-08.md)
for invariants `R1–R8`, acceptance gates, and shipped vs external verification
boundaries.

Keep `looplab/core/` and `looplab/protocol/` strictly on the Python standard
library with zero domain or LLM imports. Put domain policies, role schemas, and
orchestrators in packs (`looplab/packs/`), runtime acceptance verifiers in
`looplab/runtime/`, and external connectors in `looplab/adapters/`. Validate all
changes on CPU with `CUDA_VISIBLE_DEVICES="" pytest tests` and
`ruff check looplab tests --select F,E,W,B,C4,BLE,SIM`. Keep protected label
bytes, `0600` regular-file vault ledgers, and statistical alpha-spending custody
at the trusted scorer. Bind Confluence publication to the approved target, base
version, direct parent, content SHA-256, and causal action marker before
accepting readback.
