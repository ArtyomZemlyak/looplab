# HTTP Control Plane & Stdlib MCP Reference

CLI, Python SDK, HTTP (`/v1/*`), and stdio MCP (`ll mcp`) share one canonical
command schema (`looplab.protocol.schema_gen`) with byte-for-byte response parity.

## 1. Authentication & Transports
- **Unix domain socket (default):** `$LOOPLAB_STATE_DIR/control.sock` (`0600`, `SO_PEERCRED` same-UID owner authentication; serialized via `<sock>.lock` returning `423 RESOURCE_BUSY` on contention).
- **HTTP / HTTPS:** Requires `X-LoopLab-Owner: <LOOPLAB_OWNER_TOKEN>` or `X-LoopLab-Worker: <LOOPLAB_WORKER_TOKEN>`. Loopback plain HTTP requires explicit `--allow-loopback-http`; non-loopback binds require `--cert` and `--key`.

## 2. Canonical Protocol Endpoints (`POST /v1/*`)
All write endpoints return a `CommandReceipt` (`{key, request_digest, committed_seq, http_status, response, error}`).
- `POST /v1/start` — `StartCommand` (`create_spec`, `study_id`, `domain`, `preset`, `guidance`, `mode`, `protocol`, `takeover`).
- `POST /v1/submit` — Tagged union on `kind`:
  - `"experiment"` (`ExperimentPayload`), `"eval"` (`EvalPayload`), `"adopt"` (`AdoptPayload`), `"card"` (`CardPayload`), `"artifact"` (`ArtifactPayload`), `"problem"` (`ProblemPayload`), `"lesson"` (`LessonPayload`), `"verdict"` (`VerdictPayload` incl. optional `tactical_decision: "PIVOT"`), `"amend"` (`AmendPayload`), `"disclosure"` (`ProtectedDisclosure`).
- `POST /v1/status` — `StatusCommand` (`study_id`, `detail: "meter" | "full"`, `cursor`, `scope_key`).
- `POST /v1/next` — `NextCommand` (peek/claim/renew obligation) **or** `WaitCommand` (`{"targets": ["..."], "timeout_s": 30}`; resolves unique `>=8`-char attempt/stage prefixes).
- `POST /v1/ack` — `AckCommand` (`obligation_id`, `claim_rev`, `envelope`, `status`, `payload`).
- `POST /v1/finish` — `FinishCommand` (`study_id`, `intent: "complete" | "abort"`, `summary`, optional `fact_refs`, `findings`).
- `GET /openapi.json` — Generated OpenAPI 3.1 schema.

## 3. Web UI & Auxiliary Routes (`ll ui`)
- `GET /api/knowledge?kind=Lineage|Entities|Search&study_id=...` — Lineage DAG, strategy summary, and ACL-filtered FTS5 knowledge graph.
- `GET /api/telemetry` — Live GPU/CPU utilization snapshot.
- `GET /api/pipeline`, `PUT /api/pipeline/{blade_id}`, `POST /api/blades/{blade_id}/run` — 3-shelf Director blade governance.
- `GET /api/approvals/publications`, `POST /api/approvals/publications/approve` — Human-gated publication outbox.

## 4. Error Status Codes (`ErrorCode`)
- `400 INVALID_REQUEST` — Schema/validation refusal.
- `401 UNAUTHENTICATED` / `403 FORBIDDEN_CAPABILITY` — Missing credentials or worker calling owner-only mutation.
- `409 PROTOCOL_REV_CONFLICT` / `STALE_DRIVER_TERM` / `STALE_CLAIM_REV` / `IDEMPOTENCY_PAYLOAD_MISMATCH`.
- `412 ISOLATION_UNENFORCEABLE` — Requested contour/filesystem guarantee unavailable on host.
- `422 ADMISSION_REFUSED` — Scoped `Kill-List` guard, budget cap, or missing evidence (`guard_id`, `evidence_ref`).
- `423 RESOURCE_BUSY` / `EMBARGO_ACTIVE` / `LOCKBOX_EXHAUSTED` (`retryable=True` errors never poison `command_receipts`).
- `503 EXECUTION_UNKNOWN` — Ambiguous custody; reconcile before retrying.

## 5. Stdlib MCP Server (`ll mcp`)
Zero-dependency JSON-RPC 2.0 server over `stdin`/`stdout` exposing `initialize`, `tools/list`, and `tools/call` for `start`, `submit`, `status`, `next` (covers `wait`), `ack`, and `finish`.
