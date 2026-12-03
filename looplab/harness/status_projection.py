"""Bounded read-side status for native event logs and external attempt receipts."""
from __future__ import annotations

from collections import OrderedDict
import copy
import json
import os
import threading
import time
from pathlib import Path

from looplab.core.external_telemetry import compact_cli_telemetry
from looplab.core.jsonutil import strict_json_loads
from looplab.core.models import coerce_node_id
from looplab.core.redact import redact_persisted_text
from looplab.events.invalidation import node_evidence
from looplab.core.atomicio import same_file_entry
from looplab.events.replay_ctx import resolve_event_generation

MAX_STATUS_BYTES = 4096
_READ_BYTES = 512 * 1024
_CHUNK_BYTES = 64 * 1024
_ANCHOR_BYTES = 128
_SLOTS = threading.BoundedSemaphore(8)
_CACHE: OrderedDict[Path, tuple[float, dict]] = OrderedDict()
_LOG_INDEX: OrderedDict[Path, dict] = OrderedDict()
_PENDING: dict[Path, dict] = {}
_GUARD = threading.Lock()
_TERMINALS = {"node_evaluated", "node_failed"}
_FIELDS = ("process_exited", "lease_released", "artifacts_durable")


def _new_scan_state() -> dict:
    return {
        "revoked": set(),
        "node_gen": {},
        "aborted": set(),
        "settled_terminals": set(),
        "latest": None,
        "trace_export_health": None,
    }


def _apply_log_event(acc: dict, event: dict) -> None:
    kind = event.get("type")
    payload = event.get("data", {})
    if payload is None:
        payload = {}
    if not isinstance(kind, str) or not isinstance(payload, dict):
        raise ValueError("malformed event envelope in events.jsonl")

    if kind == "trace_export_health":
        acc["trace_export_health"] = "degraded"
        return
    if kind == "evidence_invalidated":
        subj = payload.get("subject")
        if isinstance(subj, str) and subj:
            acc["revoked"].add(subj)
        return
    if kind == "node_tombstoned":
        raw_ids = payload.get("node_ids")
        if isinstance(raw_ids, list):
            for raw_id in raw_ids:
                nid = coerce_node_id({"node_id": raw_id})
                if nid is not None:
                    acc["aborted"].add(nid)
        return

    if kind not in ("node_created", "node_reset", "node_aborted", "node_eval_started", *_TERMINALS):
        return

    nid = coerce_node_id(payload)
    if nid is None:
        if "node_id" in payload:
            raise ValueError("corrupt node_id in lifecycle event")
        return

    if kind == "node_created":
        acc["node_gen"].setdefault(nid, 0)
        return
    if kind == "node_aborted":
        acc["aborted"].add(nid)
        return
    if kind == "node_reset":
        if nid in acc["aborted"]:
            return
        cur_gen = acc["node_gen"].get(nid, 0)
        state_tag, gen = resolve_event_generation(payload, cur_gen)
        if state_tag == "invalid":
            raise ValueError("corrupt generation stamp on node_reset")
        if gen != cur_gen:
            return
        new_gen = cur_gen + 1
        acc["node_gen"][nid] = new_gen
        if acc["latest"] is not None and acc["latest"]["nid"] == nid:
            acc["latest"] = None
        return

    cur_gen = acc["node_gen"].setdefault(nid, 0)
    if nid in acc["aborted"] and not (kind == "node_failed" and payload.get("reason") == "aborted"):
        return

    if kind == "node_eval_started":
        state_tag, gen = resolve_event_generation(payload, cur_gen)
        if state_tag == "invalid" or gen is None:
            raise ValueError("corrupt generation stamp on node_eval_started")
        if gen != cur_gen or (nid, gen) in acc["settled_terminals"]:
            return
        raw_att = payload.get("attempt")
        inline_att = raw_att if type(raw_att) is int and raw_att >= 0 else 0
        acc["latest"] = {
            "nid": nid,
            "generation": gen,
            "inline_attempt": inline_att,
            "kind": kind,
            "extras": {k: payload[k] for k in (*_FIELDS, "gate_verdict") if k in payload},
        }
        return

    # Terminal event (`node_evaluated` | `node_failed`):
    # Decode lifecycle generation via `resolve_event_generation(..., legacy_attempt=True)` so modern
    # `(generation, attempt)` pairs bind strictly on `generation`, legacy unstamped logs bind to 0,
    # and corrupt generation stamps fail closed.
    state_tag, gen = resolve_event_generation(payload, 0, legacy_attempt=True)
    if state_tag == "invalid" or gen is None:
        raise ValueError("corrupt generation stamp on terminal event")
    if gen != cur_gen:
        return

    # First-terminal-wins per `(node_id, generation)` (`CLAUDE.md` invariant #2).
    if (nid, gen) in acc["settled_terminals"]:
        return
    acc["settled_terminals"].add((nid, gen))

    if "attempt" in payload and "generation" in payload:
        raw_att = payload.get("attempt")
        if raw_att is not None and (type(raw_att) is not int or raw_att < 0):
            raise ValueError("corrupt inline attempt ordinal on terminal event")
        inline_att = 0 if raw_att is None else raw_att
    else:
        inline_att = 0

    acc["latest"] = {
        "nid": nid,
        "generation": gen,
        "inline_attempt": inline_att,
        "kind": kind,
        "extras": {k: payload[k] for k in (*_FIELDS, "gate_verdict") if k in payload},
    }


def _scan_event_log(log_path: Path) -> dict:
    """Scan `events.jsonl` from byte 0 using a verified incremental watermark, failing closed on corruption."""
    with log_path.open("rb") as stream:
        st = os.fstat(stream.fileno())
        file_id = same_file_entry(st)
        size = int(st.st_size)

        with _GUARD:
            cached_idx = _LOG_INDEX.get(log_path)

        acc = None
        offset = 0
        if (
            cached_idx is not None
            and cached_idx["file_id"] == file_id
            and size >= cached_idx["offset"]
        ):
            anchor_pos = max(0, cached_idx["offset"] - len(cached_idx["anchor"]))
            stream.seek(anchor_pos)
            if stream.read(len(cached_idx["anchor"])) == cached_idx["anchor"]:
                offset = cached_idx["offset"]
                acc = copy.deepcopy(cached_idx["state"])

        if acc is None:
            acc = _new_scan_state()
            offset = 0

        stream.seek(offset)
        carry = b""
        consumed = offset
        last_window = cached_idx["anchor"] if offset > 0 and cached_idx is not None else b""

        while True:
            chunk = stream.read(_CHUNK_BYTES)
            if not chunk:
                break
            buf = carry + chunk
            parts = buf.split(b"\n")
            carry = parts.pop()
            for raw_line in parts:
                consumed += len(raw_line) + 1
                line = raw_line.rstrip(b"\r")
                if not line:
                    continue
                try:
                    event = strict_json_loads(line)
                except ValueError as exc:
                    raise ValueError("corrupt JSON row in events.jsonl") from exc
                if not isinstance(event, dict):
                    raise ValueError("event row must be a JSON object")
                _apply_log_event(acc, event)
            # Track trailing committed bytes for the next incremental anchor check.
            committed_chunk = buf[: len(buf) - len(carry)]
            if committed_chunk:
                last_window = (last_window + committed_chunk)[-_ANCHOR_BYTES:]

        with _GUARD:
            _LOG_INDEX[log_path] = {
                "file_id": file_id,
                "offset": consumed,
                "anchor": last_window,
                "state": copy.deepcopy(acc),
            }
            _LOG_INDEX.move_to_end(log_path)
            if len(_LOG_INDEX) > 128:
                _LOG_INDEX.popitem(last=False)
        return acc


def _native(path: Path) -> dict:
    scan = _scan_event_log(path / "events.jsonl")
    result: dict = {"mode": "native", "trust": None, "status": "unknown"}
    if scan["trace_export_health"]:
        result["trace_export_health"] = scan["trace_export_health"]
    latest = scan["latest"]
    if latest is not None:
        nid = latest["nid"]
        gen = latest["generation"]
        inline_att = latest["inline_attempt"]
        kind = latest["kind"]
        result["status"] = kind
        result["trust"] = "evaluator_verified" if kind == "node_evaluated" else None
        result["attempt_id"] = f"{nid}/{gen}/{inline_att}"
        result.update(latest["extras"])
        if node_evidence(nid, gen) in scan["revoked"]:
            result["status"] = "INVALIDATED"
            result["trust"] = None
            result["gate_verdict"] = None
    return result


def _read_source(path: Path) -> dict:
    if path.is_dir():
        return _native(path)
    with path.open("rb") as stream:
        raw = stream.read(_READ_BYTES + 1)
    if len(raw) > _READ_BYTES:
        raise ValueError("receipt exceeds read cap")
    row = strict_json_loads(raw)
    if not isinstance(row, dict):
        raise ValueError("receipt must be an object")
    if row.get("mode") != "imported":
        if row.get("trust") != "external_observed":
            raise ValueError("not an external attempt receipt")
        row["mode"] = "wrapped"
        if type(row.get("exit_code")) is int:
            row.setdefault("process_exited", True)
    elif path.parent.name == "imported-attempts" and isinstance(row.get("attempt_id"), str):
        events_path = path.parent.parent / "events.jsonl"
        if events_path.is_file():
            scan = _scan_event_log(events_path)
            target = f"import:{row['attempt_id']}"
            if target in scan["revoked"]:
                row = {**row, "status": "INVALIDATED", "trust": None, "gate_verdict": None}
    return row


def _projection(path: Path, row: dict, health: str) -> dict:
    out = {"source": redact_persisted_text(str(path), max_chars=180),
           "source_health": health}
    for key in ("mode", "status", "trust", "attempt_id", "incarnation", "gate_verdict", "trace_export_health"):
        value = row.get(key)
        out[key] = redact_persisted_text(value, max_chars=100) if isinstance(value, str) else None
    for key in _FIELDS:
        value = row.get(key)
        out[key] = value if type(value) is bool else None
    if row.get("mode") == "wrapped" and "harness_telemetry" in row:
        out["harness_telemetry"] = compact_cli_telemetry(row["harness_telemetry"])
    status = row.get("status")
    out["execution"] = out["status"] or "unknown"
    out["lease"] = ("released" if row.get("lease_released") is True
                    else "quarantined" if status == "outcome_unknown" and row.get("devices")
                    else "held" if row.get("lease_released") is False
                    else "not_requested" if row.get("mode") == "wrapped" and row.get("devices") == []
                    else "unknown")
    out["artifacts"] = ("durable" if row.get("artifacts_durable") is True
                        else "verified_local" if row.get("artifacts")
                        else "unverified")
    out["science"] = out["gate_verdict"] or "unverified"
    out["publication"] = "published" if row.get("publication_verified") is True else "unverified"
    out["next_safe_action"] = (
        "refresh_status" if health != "fresh" or status in ("claimed", "running", "node_eval_started")
        else "reconcile_process_tree" if status == "outcome_unknown"
        else "review_failure" if status in ("failed", "aborted", "INVALIDATED", "node_failed")
        else "inspect_status_source" if status in (None, "unknown")
        else "verify_evidence"
    )
    if row.get("mode") == "wrapped":
        from looplab.harness.gpu_telemetry import attempt_telemetry_path, tail_bytes

        log_path = path.with_suffix(".combined.log")
        if row.get("log_path") == log_path.name and not log_path.is_symlink():
            tail = tail_bytes(log_path, 8192).decode("utf-8", "replace")
            out["log_tail"] = redact_persisted_text(tail[-600:], max_chars=600)
        telemetry_path = attempt_telemetry_path(path)
        if row.get("telemetry_path") == telemetry_path.name and not telemetry_path.is_symlink():
            tail = tail_bytes(telemetry_path, 8192)
            for line in reversed(tail.split(b"\n")[:-1]):
                try:
                    tick = strict_json_loads(line)
                    if not isinstance(tick, dict) or len(encode_status(tick)) > 900:
                        continue
                except (ValueError, RecursionError):
                    continue
                out.setdefault("live_telemetry", tick)
                if type(tick.get("step")) is int:
                    out["step"] = tick["step"]
                    break
    for key in ("log_tail", "live_telemetry", "harness_telemetry", "step"):
        if len(encode_status(out)) <= MAX_STATUS_BYTES:
            break
        out.pop(key, None)
    if len(encode_status(out)) > MAX_STATUS_BYTES:
        for key in ("source", "incarnation", "attempt_id", "trace_export_health",
                    "trust", "mode", "gate_verdict", "status"):
            out[key] = None
            if key == "gate_verdict":
                out["science"] = "unverified"
            if key == "status":
                out["execution"] = "unknown"
            if len(encode_status(out)) <= MAX_STATUS_BYTES:
                break
    return out


def discover_attempts(root: Path, *, name: str = "", idempotency_key: str = "") -> list[Path]:
    """Find campaign receipts by slug and/or key without requiring native run state."""
    from looplab.harness.external_attempts import _NAME_RE, _digest

    if not (name or idempotency_key) or (name and (not _NAME_RE.fullmatch(name) or ".." in name)):
        raise ValueError("specify a safe attempt name or an idempotency key")
    key = _digest(idempotency_key) if idempotency_key else None
    pattern = f"{key[:32]}.json" if key else "*.json"
    names = [root / name] if name else sorted(root.iterdir()) if root.is_dir() else []
    paths = []
    for directory in names:
        attempts = directory / "attempts"
        if not directory.is_symlink() and not attempts.is_symlink():
            paths.extend(path for path in attempts.glob(pattern) if not path.is_symlink())
    imports = root / "imported-attempts"
    if not imports.is_symlink():
        for path in imports.glob("*.json"):
            if path.is_symlink():
                continue
            try:
                row = _read_source(path)
            except (OSError, ValueError):
                continue
            if ((not name or row.get("name", row.get("attempt_id")) == name)
                    and (not key or row.get("key_digest") == key)):
                paths.append(path)
    return sorted(paths)


def attempt_status(path: Path, *, timeout: float = 0.25) -> dict:
    """Reuse a bounded stale projection on slow I/O, while failing closed on corrupt sources."""
    def read():
        try:
            row = _projection(path, _read_source(path), "fresh")
            with _GUARD:
                _CACHE[path] = (time.monotonic(), row)
                _CACHE.move_to_end(path)
                if len(_CACHE) > 128:
                    _CACHE.popitem(last=False)
            inflight["row"] = row
        except (ValueError, TypeError, AttributeError, RecursionError):
            inflight["corrupt"] = True
            inflight["row"] = None
            with _GUARD:
                _CACHE.pop(path, None)
                _LOG_INDEX.pop(path / "events.jsonl", None)
        except OSError:
            inflight["row"] = None
        finally:
            inflight["done"].set()
            with _GUARD:
                if _PENDING.get(path) is inflight:
                    _PENDING.pop(path, None)
                _SLOTS.release()

    with _GUARD:
        cached = _CACHE.get(path)
        inflight = _PENDING.get(path)
        if inflight is None and _SLOTS.acquire(blocking=False):
            inflight = {"done": threading.Event(), "row": None, "corrupt": False}
            _PENDING[path] = inflight
            threading.Thread(target=read, daemon=True).start()
    if inflight is not None and inflight["done"].wait(timeout=max(0.0, timeout)):
        if inflight["row"] is not None:
            return copy.deepcopy(inflight["row"])
        if inflight.get("corrupt"):
            return _projection(path, {}, "unavailable")
    with _GUARD:
        cached = _CACHE.get(path)
    if cached and time.monotonic() - cached[0] <= 60:
        return {**copy.deepcopy(cached[1]), "source_health": "stale",
                "next_safe_action": "refresh_status"}
    return _projection(path, {}, "unavailable")


def _contract_verdict_if_bound(path: Path) -> dict | None:
    from looplab.harness import evaluation_faithfulness as faithfulness

    sidecar = faithfulness.external_contract_sidecar(path)
    if not sidecar.is_file() or sidecar.is_symlink():
        return None
    try:
        with sidecar.open("rb") as stream:
            raw = stream.read(_READ_BYTES + 1)
        if len(raw) > _READ_BYTES:
            raise ValueError("contract exceeds read cap")
        binding = strict_json_loads(raw)
        if not isinstance(binding, dict):
            raise ValueError("contract must be an object")
    except (OSError, ValueError, RecursionError):
        return {"status": "unknown", "reason": "external contract sidecar unreadable"}
    return faithfulness.external_receipt_verdict(path, binding, observed_digests={})


def compare_attempts(paths: list[Path], *, timeout: float = 0.5) -> dict:
    """Project attempts with one shared time and wire-size budget."""
    from looplab.harness import evaluation_faithfulness as faithfulness

    deadline = time.monotonic() + timeout
    result = {"version": 1, "attempts": [], "omitted": len(paths)}
    verdicts: list[dict] = []
    for path in paths[:12]:
        row = attempt_status(path, timeout=min(0.25, max(0, deadline - time.monotonic())))
        verdict = _contract_verdict_if_bound(Path(path))
        rows = [*result["attempts"], row]
        updated = {**result, "attempts": rows, "omitted": len(paths) - len(rows)}
        next_verdicts = [*verdicts, verdict] if verdict is not None else verdicts
        if len(next_verdicts) >= 2:
            head = next_verdicts[0]
            changed: set[str] = set()
            statuses = []
            for other in next_verdicts[1:]:
                cmp = faithfulness.compare(head, other)
                statuses.append(cmp.get("status"))
                changed.update(cmp.get("changed_facets") or ())
            overall = ("rejected" if "rejected" in statuses
                       else "attested" if all(s == "attested" for s in statuses)
                       else "unknown")
            updated["contract_comparability"] = {
                "comparable": overall != "rejected" and not changed,
                "status": overall,
                "changed_facets": sorted(changed),
            }
        if len(encode_status(updated)) > MAX_STATUS_BYTES:
            break
        result = updated
        verdicts = next_verdicts
    return result


def encode_status(row: dict) -> bytes:
    return json.dumps(row, ensure_ascii=True, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()
