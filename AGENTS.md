# LoopLab 2.0 repository

Use `ll guide` and the [operator guide](docs/operator-guide.md) for the installed
CLI. See [architecture 92](docs/92-looplab-2-master-architecture-2026-12-08.md)
for invariants and acceptance gates.

Keep `looplab/core/` and `looplab/protocol/` on the Python standard library.
Put domain policy and launchers in packs or composition, and external connectors
in adapters. Validate changes on CPU with `CUDA_VISIBLE_DEVICES="" pytest tests`
and `ruff check looplab tests --select F,E,W,B,C4,BLE,SIM`. Keep protected label
bytes and ticket custody at the trusted scorer. Bind publication to the approved
target, version, direct parent and content, then verify remote readback.
