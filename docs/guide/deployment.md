# Deployment

The local CLI needs **no Docker**, and no network when you pass `--backend toy` (since 2026-08-04
`backend` defaults to `llm`, so a default run expects a reachable LLM endpoint). This guide covers the two scenarios where extra
infrastructure matters: the **untrusted sandbox tier** and the **one-command Compose stack** for a
single-operator, self-hosted setup.

## The untrusted sandbox tier

The sandbox tier is chosen by **trust mode**, not your environment:

| `trust_mode` | Sandbox | When |
|---|---|---|
| `trusted_local` (default) | `SubprocessSandbox` | Your own research on your own box — process isolation, timeout, tree-kill (the run's process group plus the live descendants that left it; [what it cannot reach](generating-code.md#how-the-commands-run-and-whats-safe)), output caps. No Docker. |
| `untrusted` | `DockerSandbox` (`--network none`) | Executing code on infrastructure that must protect other users (hosted / multi-tenant UI) |
| `hostile` | `DockerSandbox` (`--network none` + gVisor `--runtime runsc`) | Actively hostile code — kernel-level isolation on top of the untrusted tier (`make_sandbox` sets `runtime=runsc`) |

```bash
export LOOPLAB_TRUST_MODE=untrusted
export LOOPLAB_DOCKER_IMAGE=python:3.12-slim     # bake the framework's deps into this image
```

Because the container runs `--network none`, a candidate can't fetch anything at eval time — the
image must already contain the dependencies. Bounded stdout/stderr tails in events, traces and the UI
are always screened for known credential shapes and for the values of your own secret-named env vars;
`redact_output` (ON by default since 2026-08-15) adds the high-entropy pass on top — composition-screened
(mixed case + digits, `/` a separator) so it masks base64-shaped credentials and not the file paths in
your tracebacks. Neither scrubs raw node-workdir `setup.log`,
stage logs, `eval.log`, source or artifacts. Do not expose secrets to candidate code, and
protect/retain the run root as sensitive data.

> **Docker is only required for this tier (and the Compose stack below).** The local CLI never needs
> it.

## Docker Compose stack (LLM + UI + engine)

For a trusted single-operator machine, `docker-compose.yml` brings up the model, UI and runner with one
command. It defaults to `trusted_local`, so candidate code executes inside the application container;
this stack is **not** a multi-tenant or untrusted-code boundary. Run `untrusted`/`hostile` evaluation on
a separately prepared host/worker with Docker (and gVisor for `hostile`) rather than assuming the app
container can create nested sandboxes. Requires Docker with the NVIDIA GPU runtime (Docker Desktop +
WSL2 is fine).

### Services

| Service | Role | Port |
|---|---|---|
| `sglang` | Serves a 4-bit MoE on the GPU via SGLang, OpenAI-compatible | `:30000` |
| `ui` | The live React UI + control plane (`looplab ui`) | `:8765` |
| `run` | A one-shot engine runner (compose profile `tasks`), started on demand | — |

### Bring it up

```bash
cp .env.example .env                       # model id, ports, context length, etc.
docker compose up -d sglang ui             # start the model + UI (first run downloads weights)
docker compose logs -f sglang              # watch the one-time model load (minutes)
# open http://localhost:8765

# run an autonomous experiment against the containerized model:
docker compose run --rm run \
    looplab run examples/regression_task.json --backend llm --max-nodes 14
```

LoopLab is wired to the model purely by env:

```bash
LOOPLAB_BACKEND=llm
LOOPLAB_LLM_BASE_URL=http://sglang:30000/v1
LOOPLAB_LLM_MODEL=...
```

The model, ports, VRAM fraction, context length, and SGLang flags are all tunable in `.env`. Run
artifacts land in `./runs`, shared with the host and the UI. The named `looplab-state` volume is mounted
at `/root/.looplab` in both application services, so default cross-run memory and knowledge survive
`docker compose run --rm` and are shared with the UI. Back up that volume separately; it can contain
research notes and evidence.

### Notes

- Structured output uses Qwen's native tool-call parser (`--tool-call-parser qwen`).
  `LOOPLAB_LLM_GUIDED_JSON` is **off** by default (SGLang's guided_json produced empty `{}` for some
  models) — set it to `1` in `.env` only if a weaker model needs constrained decoding.
- **Exposure:** both ports publish to `127.0.0.1` only by default. The UI control plane is
  unauthenticated unless `LOOPLAB_UI_TOKEN` is set, so it is not put on the LAN implicitly. To serve
  it beyond localhost, set a strong token, `UI_BIND=0.0.0.0`, and list every public hostname in
  `LOOPLAB_UI_HOSTS` (comma-separated). Host validation prevents DNS rebinding a browser into the
  local control plane. The token is not embedded in HTML: the owner enters it in the unlock screen
  and it stays in that browser tab's `sessionStorage`.
- SGLang's `:30000` endpoint has no API authentication in this Compose file. `LOOPLAB_UI_TOKEN`
  protects only the LoopLab control plane, not the model server. Keep SGLang on loopback/a private
  network or put an authenticated gateway/firewall in front of it.
- The Compose UI healthcheck calls process-liveness `/api/health`; it does not prove that the run root
  is writable or that SGLang can answer a model request. Production readiness monitoring must check
  those dependencies separately.

## Owner access and read-only review links

`LOOPLAB_UI_TOKEN` protects mutations and sensitive owner reads. When it is configured, the browser
first shows **Unlock LoopLab controls**; enter the same value there. The SPA sends it as
`X-LoopLab-Token` for the rest of that tab. Neither the owner page nor `/review` contains the token in
HTML, and it is not written to a persistent browser store.

### What an UNSET `LOOPLAB_UI_TOKEN` means

Quick start is **open by default**, on local, JupyterHub/proxy and non-loopback binds.
No owner token is minted or requested unless you configure authentication. An existing
`~/.looplab/ui-token` file is not automatically activated in open mode.

| Startup configuration | Behavior |
|---|---|
| No auth settings | No login; anyone reaching the server has owner access. Default bind stays `127.0.0.1`. |
| `LOOPLAB_UI_TOKEN` supplied | Require that owner token, regardless of other flags. |
| `LOOPLAB_UI_REQUIRE_AUTH=1` | Require login; mint/reuse the private token file if no value was supplied. |
| `LOOPLAB_UI_ANONYMOUS=1` | Legacy opt-out from automatic minting, including when REQUIRE_AUTH is set; does not override a supplied token. |

The minted file is `~/.looplab/ui-token` (`LOOPLAB_UI_TOKEN_FILE` overrides it).
Read it with `cat ~/.looplab/ui-token` and enter it at **Unlock LoopLab controls**.
On POSIX it is private `0600`; on Windows keep it in your private profile directory.
The token never appears in HTML and stays in the tab's `sessionStorage` after login.

### Optional Host / Origin checks

`LOOPLAB_UI_CHECK_ORIGIN=1` enables both Host validation and mutation Origin validation.
They are off by default, so opening a proxied URL needs no hostname allow-list for quick start.
With checks enabled, `LOOPLAB_UI_HOSTS` allows public hostnames; their HTTPS/default-port
origins are accepted. Other origins may be listed explicitly in `LOOPLAB_UI_CORS`.
CORS response-read policy remains separate from these checks.
Even with the checks off, a mutating `/api/` request the browser itself marks
`Sec-Fetch-Site: cross-site` or `same-site` (another site, or another port of this host) is
refused (403) unless its Origin is listed in `LOOPLAB_UI_CORS`: a page you visit cannot launch a
run through the open UI. This needs no configuration.
Proxied same-origin pages and CLI/TUI clients are unaffected.

For a shared/public server, opt into auth and URL checks or use an authenticated proxy:

```bash
LOOPLAB_UI_REQUIRE_AUTH=1 LOOPLAB_UI_CHECK_ORIGIN=1 LOOPLAB_UI_HOSTS=lab.example.org looplab ui --host 0.0.0.0
```

An open UI grants owner access to all reachable callers, which is also why `looplab harness-mcp`
connects to it with no token (the beginner's external-agent path). A `LOOPLAB_HARNESS_TOKEN` can
coexist with open UI without a separate owner token; requests presenting it still retain
agent restrictions. It does not protect the open owner plane from callers omitting it.
Use a different owner token when enabling owner login. Review link creation still requires
owner auth; an open server is not a safe sharing boundary.

### Where a launch may read its task from

`POST /api/start` accepts either an inline `task` object or a `task_file` path. A `task_file` is
**allow-listed**: it must resolve under one of the declared task directories — the repo's
`examples/`, the run root the server was started on, and `$LOOPLAB_TASKS_DIR` if set. Anything else
is refused with `400 task_file_not_allowed`, naming the allowed roots and never echoing the rejected
path. The path is resolved *before* it is checked, so a symlink planted inside an allowed root that
points outside it is refused too, and the check runs before any probe that would report whether a
file exists. This is the same list `GET /api/tasks` builds the launch pick-list from, so what the UI
offers and what the launcher accepts cannot drift apart. Set `LOOPLAB_TASKS_DIR` to declare task
directories outside the run root — it takes an `os.pathsep`-separated **list**, so having tasks in two
places is not a reason to point it at their common ancestor and declare a whole disk.

The allow-listed file is then read **once, through one descriptor**, and the bytes read are the bytes
parsed and the bytes fingerprinted into the launch token. A name that passed the check and a file
that gets parsed are not the same thing: the file is opened `O_NOFOLLOW` on the already-resolved path
(so a final component that became a symlink *after* the check is refused), non-regular files such as
a FIFO are refused instead of blocking the request, two `fstat`s of the descriptor bracket the read, an
`lstat` binds the name to that descriptor, and the descriptor is read back and must still hold exactly
the bytes read — a timestamp cannot see a same-size rewrite that lands inside one tick of the clock
that stamps it — so a file replaced or rewritten mid-read is refused with `422 task_source_changed`
rather than parsed. The genesis card applies the same allow-list before it
reads a `task_file` to decide its display-only backend hint.

Note that this bounds an *authenticated* caller: it is not part of the token boundary but a limit on
what the owner credential itself can reach. Point `LOOPLAB_TASKS_DIR` at a directory you are willing
to have parsed, and no wider.

The live owner run stream is protected by the same deny-by-default owner API boundary. The SPA uses an
authenticated `fetch`-based SSE client because native `EventSource` cannot attach `X-LoopLab-Token`.
Reconnects currently receive a fresh complete snapshot; the browser may send `Last-Event-ID`, but the server
does not offer resumptive delta delivery from that header. Do not exempt `/api/runs/{id}/events` at a reverse proxy.
Read-only review links do not receive that owner stream: their dedicated `/api/review/*` projections stay
capability-scoped and polling-based. SSE responses are never gzip-buffered.

Inside an owner run, **Copy view** produces a generation-fenced diagnostic fragment such as
`#/run/<id>?gen=…&node=…&tab=…`. It copies context, not authority: a recipient still needs the owner
credential to open that URL. The generation remains in an otherwise-default copied view. Historical
Inspector/Report detail sends `seq` plus `expected_generation`; the server checks that generation
before and after folding without holding the command lock across the fold, and returns `409` if the
run was reset or replaced.

Read-only sharing is available only when this owner credential is configured. From a run's
**Lab → Comments & sharing** panel, the owner chooses an expiry (one hour through 30 days), optionally
includes redacted source evidence, and creates a link. The link is a one-run bearer capability:

- a review URL has the form `/review#/rv_…?gen=…&node=…`: the bearer and diagnostic state are both
  after `#`, never in the HTTP path/query or a proxy access log;
- the server stores only its digest under `<run-root>/.reviews/` and returns the bearer once;
- reviewer requests are confined to the dedicated GET-only `/api/review/*` namespace; an unknown API
  path returns JSON `404` rather than falling through to the owner SPA;
- every capability is bound to the exact 64-hex run generation captured while the run sequencer is
  held. Each review projection uses short pre/post sequencer fences for path/generation validation,
  while its state fold or metrics read runs outside the exclusive owner-command lock;
- `summary` includes the DAG/report, masked configuration, cost, and derived metrics;
- optional `evidence` adds redacted node source/results and parent diff through an explicit field
  allow-list, so a future Node field is not disclosed by default;
- minted review context is capability-scoped: summary permits summary-safe tabs/panels, evidence may
  add Code and Compare, and both remove historical `seq` plus raw Timeline `q`/`kinds`;
- raw logs and captured process output including `stdout_tail`/`stderr_tail`, prompts, traces, live sidecars,
  artifacts, Assistant, owner settings, and every mutation remain unavailable;
- expiry, revocation, and generation binding are checked on every request. Reset, replacement,
  deletion, or a legacy/malformed missing generation ends the old link with `410 Gone` and **Review
  access ended**; the owner must create a new link for the replacement generation, and the old bearer
  is never retargeted. The owner list marks that old link `stale` and keeps **Revoke** available for
  explicit cleanup. Revocation blocks future reads but cannot erase material the recipient already
  copied.

Copying an exact review view preserves the existing bearer and only state allowed by that capability;
it does not add history, raw Timeline filters, or new evidence scope.

This is scoped read-only access, not an identity provider, RBAC system, or DLP guarantee. Do not share
from anonymous mode: the server refuses link creation without `LOOPLAB_UI_TOKEN`. Known credential
patterns are redacted from the optional evidence projection, but source can still contain sensitive
project information.

## Run as a JupyterHub app (jupyter-server-proxy)

LoopLab can launch as a **first-class app inside a JupyterHub single-user server** — a tile in the
Launcher that opens the live UI with no terminal and no hand-typed URL. The default hub shell opens in-frame without login. Supplying `LOOPLAB_UI_TOKEN` or
enabling `LOOPLAB_UI_REQUIRE_AUTH=1` activates a protected shell that denies framing and
opens in a new browser tab. The legacy anonymous opt-out suppresses automatic minting.
Install the extra:

```bash
pip install "looplab[jupyterhub]"      # fastapi + uvicorn + jupyter-server-proxy + psutil
```

The `jupyter_serverproxy_servers` entry point (`looplab/serve/jupyter.py`) registers the tile: clicking it
runs `looplab ui` on a free port and proxies it at `/user/<name>/proxy/<port>/`. It selects the new-tab
target automatically when owner login is enabled. Useful env knobs on a hub:

| Env | Why |
|---|---|
| `LOOPLAB_RUN_ROOT` | Where runs are written. Defaults to `~/looplab-runs`; it survives idle-cull/pod replacement **only when the Spawner/Z2JH deployment mounts a persistent home/PVC**. Without that volume, both runs and default `~/.looplab` memory disappear with the pod. **Don't** point the run root at an S3/geesefs FUSE mount: the event protocol depends on coherent append, tail repair, locking and fsync semantics that object-backed FUSE commonly cannot provide. |
| `LOOPLAB_ALLOW_UNLOCKED_WRITER` | Safety override. The engine holds `engine.lock` as the one live reducer, while the engine and authenticated control server may append serialized records to the same log. On a FUSE/S3 mount where OS locking is unavailable the reducer lock cannot be enforced, so engine startup **fails closed**. Set this to `1` only if you externally guarantee one engine per run dir and accept best-effort append locking/durability; prefer a lock-capable local disk. |
| `LOOPLAB_UI_DIST` | A prebuilt React bundle. Set it (the image bakes one) so `looplab ui --no-build` serves instantly and never attempts an `npm build` on the noexec/FUSE home. |
| `LOOPLAB_UI_HOSTS` | Public hostname(s), comma-separated, that may reach the UI (for example `hub.example.org`). Used only with `LOOPLAB_UI_CHECK_ORIGIN=1`; local names are always allowed in that mode. |
| `LOOPLAB_UI_TOKEN` | Optional owner credential; supplying it enables login. `LOOPLAB_UI_REQUIRE_AUTH=1` enables generated-token login instead. Unset/default is open, including on JupyterHub. `LOOPLAB_UI_TOKEN_FILE` moves the minted file. |
| `LOOPLAB_UI_CHECK_ORIGIN` | Default `false`. Set `1` to enforce Host and mutation Origin checks. |
| `LOOPLAB_UI_REQUIRE_AUTH` | Default `false`. Set `1` to require owner login and mint/reuse a credential if none was supplied. |
| `LOOPLAB_LLM_BASE_URL` | The cluster LLM endpoint (the default is localhost Ollama). A wrong/unreachable endpoint is caught by the [endpoint preflight](llm-and-agents.md#endpoint-preflight-before-a-run-starts): the run is **refused before it starts**, so there is no event log and no `run_finished` event — nothing to resume, only the empty `engine.lock` the run dir was created to hold — and the operator sees one refusal message naming every unreachable role/target and [exit code 2](cli-reference.md#exit-codes-a-refusal-is-not-a-crash). On a hub that means a failed launch you can read, not a silent stuck run and not a "successful" run of empty fallback proposals. |

**Behind a non-stripping proxy** `looplab ui` auto-derives `root_path` from `JUPYTERHUB_SERVICE_PREFIX`
(no raw-uvicorn fallback needed); a stripping proxy (jsp's default) is unaffected.

**Single-user image.** `Dockerfile.jupyterhub` builds a `quay.io/jupyter/base-notebook` image with
LoopLab installed, the bundle baked + pinned, and `LOOPLAB_RUN_ROOT` set. Point your Z2JH
`singleuser.image` (or `c.Spawner.image`) at it and mount a persistent home/PVC.
For protected mode enable `LOOPLAB_UI_REQUIRE_AUTH=1` and `LOOPLAB_UI_CHECK_ORIGIN=1`,
then set `LOOPLAB_UI_HOSTS=hub.example.org`. With URL checks enabled, HTTP/non-default-port
origins also need the full origin in `LOOPLAB_UI_CORS`.

**UI shutdown.** `looplab ui` gives in-flight connections ten seconds to finish after a
shutdown signal. After that Uvicorn cancels remaining ASGI tasks, including long-lived SSE
and agent long polls, and runs normal application lifespan shutdown. Clients reconnect and
inspect the existing command receipt with the same idempotency key before retrying; a lost
HTTP response does not prove that a command was absent or failed. This is a connection-drain
limit, not a hard process deadline: blocked synchronous filesystem operations and shutdown
hooks can still delay exit. It does not change engine or mirror ownership. Check the launcher
reaper marker below before stopping a UI that spawned an active engine; do not restart healthy
experiments merely to update the UI.

**Resource lifecycle.** Under JupyterHub the UI server the Launcher tile starts reaps the engines it
spawned on shutdown (a hub cull would otherwise orphan a detached engine that keeps billing GPU/CPU
and holds the run's lock). Only that server does: the launcher marks it with
`LOOPLAB_UI_REAP_ON_EXIT=1`, while a `looplab ui` you start by hand in a hub terminal — and the
private server `looplab tui` starts — carry no marker, so stopping them leaves their runs running,
exactly as on a local box (set the variable yourself to opt a hand-started, pod-lifetime server in).
Eval subprocesses cap their BLAS/OpenMP threads to the CPUs the pod may use — the smaller of its
cpuset and its cgroup CFS quota (`cpu.max`, which hides no core and only throttles); and an OOM-killed eval
is recognised and repaired (reduce batch/model size) instead of dying silently. These are no-ops on a
local box. On a local box, GPU-owning Engine processes running as the same OS user and sharing the
same temporary-filesystem namespace coordinate through crash-released, all-or-nothing physical UUID
leases: packing remains concurrent inside a Run, disjoint sibling Runs overlap, and only colliding
devices or an exclusive legacy holder wait. The leases deliberately do not claim cross-user,
cross-container, or cross-host isolation; those boundaries need an external scheduler.

### Shared JupyterHub origin (important)

`LOOPLAB_UI_TOKEN` is a **per-deployment owner credential**, not per-user identity. It does not turn a
shared origin into an RBAC boundary.

Behind `jupyter-server-proxy`, every user's app lives under one origin —
`https://hub.example.org/user/alice/proxy/8765/`, `…/user/bob/proxy/8765/`, files at
`…/user/alice/files/…`, and other proxied apps can all live on `hub.example.org`. The same-origin
policy is **per-origin, not per-path**. LoopLab no longer embeds the owner token in the page, which
removes the former index-scraping path, and serves owner/review shells unframeable and `no-store`.
That is defence in depth, not isolation between mutually untrusted same-origin applications: they
still share the browser security principal, and the static token has no user identity or role.

LoopLab detects the hub (`JUPYTERHUB_SERVICE_PREFIX`) and logs this limitation at startup. A review
link remains server-enforced read-only, but it must not be presented as a substitute for upstream
authentication, reviewer identity, or tenant separation.

**For real per-user isolation, give each user a private origin** — a per-user subdomain
(`alice.hub.example.org`), a dedicated host/port reachable only by that user, or an authenticated
reverse proxy/network boundary — rather than a shared `…/proxy/<port>/` path. Treat
`LOOPLAB_UI_TOKEN` as the deployment owner's static control credential, not a wall between co-tenants.

### MCP servers are configured per principal

An MCP server is an arbitrary external side effect — a subprocess, or a remote endpoint holding its
own credentials — so *which* servers a session may reach is a property of the **party** driving it,
not of the process. `serve/principal.py::mcp_config_scope` decides that, and
`tools/mcp_tools.py::principal_mcp_config` resolves what it decided:

| Declared | The `owner` / `local` planes get | A `review` link, an anonymous caller, or a caller with no principal gets |
|---|---|---|
| nothing | the process-wide `LOOPLAB_MCP_CONFIG` / `LOOPLAB_MCP_SERVERS` / `<repo>/.mcp.json` — unchanged | nothing; no server is connected on their behalf |
| `LOOPLAB_MCP_CONFIG_DIR=<dir>` | `<dir>/owner.json` and `<dir>/local.json` respectively | nothing |

With a directory declared, a scope with **no file gets no servers** — it does not fall back to the
process-wide configuration. That is deliberate: falling back would hand the one party you did not
configure the servers you configured for someone else. Each file has the ordinary `.mcp.json` shape.

This is per-*plane*, not per-user: `LOOPLAB_UI_TOKEN` is a per-deployment credential (see above), so
two people sharing one token share one `owner` scope. Real per-user separation still needs a private
origin per user.

## Run directories in tmpfs: the durable mirror

A box whose durable storage is a slow network/FUSE mount (S3 through geesefs on the MiniOneRec box)
keeps the run root in tmpfs (`/dev/shm/looplab-runs`), so the engine's appends, locks and mkdirs
never wait on the mount — and a pod restart then wipes every run. `looplab run-mirror` keeps a
durable copy and `looplab run-mirror-restore` brings it back:

```bash
export LOOPLAB_RUN_MIRROR_DST=/home/jovyan/data/looplab/runs-mirror
looplab run-mirror --src /dev/shm/looplab-runs --loop --interval 300 --max-mbps 16 --exit-on-stuck
looplab run-mirror-status --src /dev/shm/looplab-runs        # last pass, lag per run, errors
# after a restart, before resuming anything:
looplab run-mirror-restore --src /dev/shm/looplab-runs --all-missing
looplab resume /dev/shm/looplab-runs/<run>
```

Each manifest has a monotonically increasing `generation`, compared under the destination lock
before publication. A worker abandoned on a FUSE timeout cannot overwrite a newer generation when
it wakes. `run-mirror-status` reports per-file `covered` / `stale` / `skipped_oversize`, plus the
`events.jsonl` `covered_seq` / `source_seq` / `lag_seq` watermark. Its readback is source-local;
`remote_flush=unconfirmed` never turns a successful local rename into an S3 durability claim.

Monitor health through `GET /api/run-mirror`: a running child is not proof that copying
progresses. `last_pass_finished_at` also advances on a failed pass; use
`last_successful_pass_finished_at` and `diagnostic` for clean-pass freshness. Older
metadata without a clean-pass timestamp remains unknown. Historical error entries
remain visible and may keep the diagnostic degraded after a later clean pass.
A timeout stops Python waiting; it cannot cancel an underlying FUSE kernel call.
The managed supervisor permits three stuck exits per rolling 30-minute window,
then retries when the window expires; this history is local to one supervisor
process. `stop_unconfirmed` means termination was not confirmed. Storage still
needs separate diagnosis and a verified backup. See
[mirror health and FUSE limits](../mirror-fuse-supervision.md).

What it guarantees (`looplab/events/run_mirror.py`):

* only changed files are copied (state in `<src>/.looplab-mirror/state.json`, re-seeded from the
  destination manifests when tmpfs lost it), throttled in bytes and file operations per second;
* `*.jsonl` is cut at its last newline, so a copy taken mid-append is never a torn log;
* every file, large ones included, is written to a temp file unique to that copy attempt and
  renamed over the previous copy, so the last good copy is never truncated, and a writer abandoned
  on a hung call never publishes over a later copy;
* each run's `.looplab-mirror.json` manifest lists every file's SHA-256; a restore verifies it,
  stages into a hidden directory and renames into place only when the event log and snapshots
  verified, and never overwrites an existing run;
* a pass never lists or `stat`s the destination; every destination call has a deadline, and a hung
  one stops the pass (recorded as `stuck`; `--exit-on-stuck` exits 3 for a supervisor to restart).
  The mirror is its own process and takes no lock the engine takes, so a hung mount cannot stall a
  run;
* a file deleted from the source drops out of the manifest on the next pass, even when nothing else
  changed, so a restore never brings back a deleted `gpu_gate.json` or sidecar;
* not copied file by file: lock files, SQLite read models (rebuilt from the log), `code/repo.git`
  and `code/worktrees`, `canary/`, and files over `--max-file-mb` (listed as `skipped`). Bases and
  recorded node attempts in `code/repo.git` are rebuilt from the log by `looplab code-status --sync`;
* an external agent's UNSUBMITTED worktree is not in the log, so each pass backs it up separately
  as `code/agent_backup/`: a `git bundle` of every `agent/<name>` branch (and a branch the agent
  switched to) plus a commit of each worktree's small uncommitted files, and the worktree metadata.
  Large files are not git's: an ignored file (checkpoints, `*.npy`, … — the repository's excludes)
  and any dirty file over 8 MiB is copied as a PLAIN file `files/<worktree>/<path>.v<version>`, the
  version taken from its full stat identity (inode and ctime too, never its bytes); a new version
  replaces the old name, whose destination copy the mirror then deletes. A name that is not UTF-8
  is skipped by name. Derived read-only (the agent's index and the run repository are never
  written); a worktree whose status and listed files did not move is not re-hashed, and the bundle
  is rebuilt only when a branch or a small file changed. After a restore, ONLY
  `looplab code-status --sync <run>` (which `run-mirror-restore` names) re-creates each branch and
  worktree — on the branch it stood on, or detached where it was detached — with its files, and
  consumes the backup; an overlay preview or `code-export` never does. An existing branch at
  another commit or worktree path is never overwritten, and a path outside the run is held to the
  `code-worktree --path` rule (reported, backup kept); while a backup is kept, the live worktrees
  are backed up beside it (`pending/`), so a second restart loses neither.
  A plain file over `--max-file-mb` is listed as `skipped` (raise the cap for checkpoints), and
  past `code_worktree.py::MAX_BACKUP_FILES` / `MAX_BACKUP_FILES_BYTES` a file is named in the
  row's `files_skipped`. The backup is the `run-mirror` command's: a `MirrorConfig` built in code
  has no `run_extras` producer.

Measured on the MiniOneRec box (S3 via geesefs, 2026-10-14): a 762-file, 27 MB run copy mirrored in
95 s at `--max-files-per-s 10`, the next pass took 0.0 s with no destination access, and the
restored copy folded to the identical `RunState`.

## Observability export

Spans are always written to `spans.jsonl` (files-as-truth, zero-dep). Diagnostic storage is capped
at 512 MiB per run across the span log, `spans.index.jsonl` and `.spans-append.jsonl`; the writer
also keeps 64 MiB free for `events.jsonl` and command receipts. At either boundary the optional
trace enters degraded mode instead of truncating its history or taking space from the control
plane. Embedders can lower these bounds with `max_total_bytes` and `control_reserve_bytes` on the
JSONL exporter. To forward the *same* spans to an OTLP collector (Jaeger / Tempo / Honeycomb),
install the extra and set the standard env:

```bash
pip install -e ".[otel]"
export OTEL_TRACES_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://collector:4318/v1/traces
```

The generic `OTEL_EXPORTER_OTLP_ENDPOINT=http://collector:4318` is supported too. No code change is
needed: LoopLab auto-wires its HTTP OTLP exporter only when OTLP (or an OTLP endpoint) is explicitly
selected. Other exporter selections such as `console`, `zipkin`, or `none` are left to the deployment's
OpenTelemetry configuration, and `OTEL_SDK_DISABLED=true` keeps the optional bridge off.

### Side-by-side rollout in an idle window

Prepare the next package in a distinct immutable directory or environment. Compare the
`package_sha256` returned by each package's `runtime_build_info()`. A release builder can
include `looplab/build-stamp.json` with that digest and the source `git_head`; the process
accepts the commit annotation only when the package digest matches. The worker takes its own
stamp and preserves the launching API's stamp in the attempt terminal.

Stop admissions and drain active attempts, queues and quarantined leases across the deployment.
The rollout controller can hold `looplab.maintenance.idle_rollout.idle_rollout` over the complete
set of run directories during the switch. It verifies the old package digest and holds each
engine lock. Before reopening admissions, verify that a process in the new environment
reports the expected digest. Keep the prior environment available for rollback. Use the same
idle procedure for rollback.
