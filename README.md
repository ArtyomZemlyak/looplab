# LoopLab 2.0

## Local CPU quickstart

Install the wheel or run `python -m pip install -e .` from the source checkout. The
`ll` command uses the local authority API and state directory. Over the default local Unix
socket, same-UID connections authenticate via OS peer credentials (`SO_PEERCRED`);
set `LOOPLAB_OWNER_TOKEN` when serving loopback HTTPS (`ll ui --cert ... --key ...`).

```bash
export CUDA_VISIBLE_DEVICES=""
export LOOPLAB_STATE_DIR="$PWD/.looplab"
ll serve --volatile-demo
```

In a second terminal, use the same environment.

```bash
ll start --request '{"create_spec":{"study_id":"cpu-demo","task_key":"demo"},"domain":"demo","protocol":{"eval_contracts":[{"eval_contract_id":"open","closure_sha256":"demo","release_id":"open","endpoint":"value"}]}}'
ll run --study-id cpu-demo --cmd 'test -z "$CUDA_VISIBLE_DEVICES"'
ll status cpu-demo
ll finish --request '{"study_id":"cpu-demo","intent":"complete","summary":"","fact_refs":[]}'
```

The default local transport is the peer-authenticated Unix socket
`$LOOPLAB_STATE_DIR/control.sock`. For browser access, start `ll ui` on loopback
with `--cert` and `--key`. Persistent authority requires SQLite 3.45 or newer
and a supported local filesystem. Use `--volatile-demo` for disposable CPU
validation on overlay or tmpfs.

The staged CLI and the local service share the configured artifact directory.
`ll run` submits to the study ledger and waits for settlement. Use `--detached`
for a local Stage DAG, including local resume from a verified checkpoint.
Protected score stages require a separate scorer deployment. Configure trusted
agent launchers with `ll serve --agent-registry /path/to/owner-backends.yaml`.

See the [documentation](docs/README.md) for architecture, pack installation and operation.
