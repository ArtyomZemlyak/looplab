# LoopLab 2.0

LoopLab records experiments, runs declared stages and keeps verified results,
resource custody and approvals in a transactional ledger. Both `looplab` and
`ll` invoke the same CLI. The kernel and protocol use the Python standard
library. The local service adds SQLite, the stage supervisor, artifact storage,
knowledge projections and optional blades.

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
ll run --study-id cpu-demo --cmd 'test -z "$CUDA_VISIBLE_DEVICES"'
ll status cpu-demo
ll finish --request '{"study_id":"cpu-demo","intent":"complete","summary":"","fact_refs":[]}'
```

The service defaults to the same-UID Unix socket at
`$LOOPLAB_STATE_DIR/control.sock`. Use `ll ui` for the dashboard. For a loopback
HTTPS listener, supply `--cert`, `--key` and `LOOPLAB_OWNER_TOKEN`. Persistent
SQLite authority requires SQLite 3.45+ and local disk. The volatile flag is for
disposable state and selects CPU-only default inventory.

Use `ll guide` and `ll <command> --help` for the installed CLI. See the [operator
guide](docs/operator-guide.md) for recovery, [packs and plugins](docs/packs-and-plugins.md)
for extension contracts and the [Unified-OneRec pipeline](docs/samokat-pipeline.md)
for the opt-in deployment.
