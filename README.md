# LoopLab 2.1

LoopLab records experiments, runs declared stage DAGs across local and cluster
accelerators, and keeps verified results, resource custody, statistical holdout
tickets, and human approvals in a transactional ledger. Both `looplab`, `ll`,
and `python -m looplab` invoke the same CLI. `looplab/core/` and
`looplab/protocol/` use only the Python standard library and contain zero LLM
or domain-specific imports. The local service wires SQLite, the stage
supervisor, content-addressed artifacts, cross-domain knowledge projections,
acceptance verifiers, and optional blade packs.

## Local CPU quickstart

Install a wheel or run `python -m pip install -e .` from the checkout. Use the
same state directory in two terminals.

```bash
export CUDA_VISIBLE_DEVICES=""
export LOOPLAB_STATE_DIR="$PWD/.looplab"
ll serve --volatile-demo
```

```bash
export CUDA_VISIBLE_DEVICES=""
export LOOPLAB_STATE_DIR="$PWD/.looplab"
ll start --request '{"create_spec":{"study_id":"cpu-demo","task_key":"demo"},"domain":"demo","protocol":{"eval_contracts":[{"eval_contract_id":"open","closure_sha256":"demo","release_id":"open","endpoint":"value"}]}}'
ll run --study-id cpu-demo --cmd 'printf "{\"value\":0.91}" > "$LOOPLAB_METRICS_PATH"'
ll status cpu-demo
ll finish cpu-demo --intent complete --summary "Verified CPU quickstart"
```

The service defaults to the same-UID Unix socket at
`$LOOPLAB_STATE_DIR/control.sock`. Use `ll ui` for the protocol API plus the
dashboard, `ll pipeline` controls, and approval endpoints (`/api/approvals/*`).
To serve an external domain pack or custom runtime composition, run
`ll ui --factory my_domain_pack.composition:from_env`. For a loopback HTTPS
listener, supply `--cert`, `--key`, and `LOOPLAB_OWNER_TOKEN`. For simultaneous
Unix and authenticated local HTTP, supply the owner token through the
environment and use `ll ui --host 127.0.0.1 --port 8765 --allow-loopback-http`.
Use `ll backup --to DIR` to export journals and `ll restore DIR --to NEW_LOCAL_DIR`
to recover with a new authority identity and mandatory reconciliation. Durable
SQLite authority requires SQLite 3.45+ and a local non-volatile filesystem; in
containers whose local root filesystem reports `overlay`, set
`LOOPLAB_ALLOW_OVERLAY_LOCAL=1` and export periodic snapshots via `ll backup`
(`LOOPLAB_BACKUP_DIR`) to durable storage; `--volatile-demo` enables disposable
state (such as `/dev/shm`) and CPU-only default inventory.

Start agent onboarding with `ll guide` (or `ll guide --json` and
`ll guide --skill <topic>`). See [`AGENTS.md`](AGENTS.md),
[`skills/INDEX.md`](skills/INDEX.md), [`docs/api/INDEX.md`](docs/api/INDEX.md),
the [operator guide](docs/operator-guide.md),
[packs and plugins](docs/packs-and-plugins.md),
[`examples/multi_arm_demo/`](examples/multi_arm_demo/README.md), and
[Architecture 92](docs/92-looplab-2-master-architecture-2026-12-08.md).
