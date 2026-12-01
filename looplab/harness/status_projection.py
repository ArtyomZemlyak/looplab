"""Bounded read-side status for native event logs and external attempt receipts."""
from __future__ import annotations

import json
import queue
import threading
import time
from collections import OrderedDict
from pathlib import Path

from looplab.core.redact import redact_persisted_text

MAX_STATUS_BYTES = 4096
_READ_BYTES = 512 * 1024
_SLOTS = threading.BoundedSemaphore(8)
_CACHE = OrderedDict()
_PENDING = {}
_GUARD = threading.Lock()
_TERMINALS = {"node_evaluated", "node_failed"}
_FIELDS = ("process_exited", "lease_released", "artifacts_durable")


def _native(path: Path) -> dict:
    with (path / "events.jsonl").open("rb") as stream:
        size = stream.seek(0, 2)
        offset = max(0, size - _READ_BYTES)
        stream.seek(offset)
        block = stream.read(_READ_BYTES)
    lines = block.split(b"\n")
    rows = (json.loads(line) for line in lines[bool(offset):-1] if line)
    result = {"mode": "native", "trust": None, "status": "unknown"}
    subject = None
    for event in rows:
        kind, payload = event.get("type"), event.get("payload", {})
        if kind == "trace_export_health":
            result["trace_export_health"] = "degraded"
        if kind == "node_eval_started" or kind in _TERMINALS:
            current = tuple(payload.get(key) for key in ("node_id", "generation", "attempt"))
            if current != subject or kind == "node_eval_started":
                for field in (*_FIELDS, "gate_verdict"):
                    result.pop(field, None)
            subject = current
            result["status"] = kind
            result["trust"] = "evaluator_verified" if kind == "node_evaluated" else None
            result["attempt_id"] = "/".join(str(value) for value in current)
            result.update({k: payload[k] for k in (*_FIELDS, "gate_verdict") if k in payload})
    return result


def _read_source(path: Path) -> dict:
    if path.is_dir():
        return _native(path)
    with path.open("rb") as stream:
        raw = stream.read(_READ_BYTES + 1)
    if len(raw) > _READ_BYTES:
        raise ValueError("receipt exceeds read cap")
    row = json.loads(raw)
    if row.get("mode") != "imported":
        if row.get("trust") != "external_observed":
            raise ValueError("not an external attempt receipt")
        row["mode"] = "wrapped"
        if type(row.get("exit_code")) is int:
            row.setdefault("process_exited", True)
    return row


def _projection(path: Path, row: dict, health: str) -> dict:
    out = {"source": redact_persisted_text(str(path), max_chars=180),
           "source_health": health}
    for key in ("mode", "status", "trust", "attempt_id", "gate_verdict", "trace_export_health"):
        value = row.get(key)
        out[key] = redact_persisted_text(value, max_chars=100) if isinstance(value, str) else None
    for key in _FIELDS:
        value = row.get(key)
        out[key] = value if type(value) is bool else None
    return out


def attempt_status(path: Path, *, timeout: float = 0.25) -> dict:
    """Reuse a bounded stale projection while one read of the same source remains stuck."""
    def read():
        try:
            row = _projection(path, _read_source(path), "fresh")
            with _GUARD:
                _CACHE[path] = (time.monotonic(), row)
                _CACHE.move_to_end(path)
                if len(_CACHE) > 128:
                    _CACHE.popitem(last=False)
            response.put(row)
        except (OSError, ValueError, TypeError, AttributeError):
            response.put(None)
        finally:
            with _GUARD:
                _PENDING.pop(path, None)
                _SLOTS.release()

    with _GUARD:
        cached = _CACHE.get(path)
        response = None
        if path not in _PENDING and _SLOTS.acquire(blocking=False):
            response = queue.Queue(maxsize=1)
            _PENDING[path] = response
            threading.Thread(target=read, daemon=True).start()
    if response is not None:
        try:
            row = response.get(timeout=timeout)
            if row is not None:
                return row
        except queue.Empty:
            pass
    if cached and time.monotonic() - cached[0] <= 60:
        return {**cached[1], "source_health": "stale"}
    return _projection(path, {}, "unavailable")


def compare_attempts(paths: list[Path], *, timeout: float = 0.5) -> dict:
    """Project attempts with one shared time and wire-size budget."""
    deadline = time.monotonic() + timeout
    result = {"version": 1, "attempts": [], "omitted": len(paths)}
    for path in paths[:12]:
        row = attempt_status(path, timeout=min(0.25, max(0, deadline - time.monotonic())))
        rows = [*result["attempts"], row]
        updated = {**result, "attempts": rows, "omitted": len(paths) - len(rows)}
        if len(encode_status(updated)) > MAX_STATUS_BYTES:
            break
        result = updated
    return result


def encode_status(row: dict) -> bytes:
    return json.dumps(row, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode()
