"""Durable CPU publication outbox with optimistic remote version checks."""
from __future__ import annotations

import hashlib
import json
import math
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from looplab.core.atomicio import strict_atomic_write_text
from looplab.core.jsonutil import canonical_json_digest, strict_json_loads
from looplab.events.eventstore import interprocess_lock


def _digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


@dataclass(frozen=True)
class Page:
    slot: str
    destination_id: str
    base_version: int
    body: bytes
    attachments: dict[str, bytes] = field(default_factory=dict)


@dataclass(frozen=True)
class Readback:
    version: int
    body: bytes


class PublicationAdapter(Protocol):
    """PUT must enforce base_version and attachment creation must be idempotent."""

    def read_page(self, destination_id: str) -> Readback: ...

    def put_page(self, destination_id: str, base_version: int, body: bytes) -> None: ...

    def read_attachment(self, destination_id: str, name: str) -> tuple[int | None, str | None] | None: ...

    def put_attachment(self, destination_id: str, name: str, body: bytes, *,
                       idempotency_key: str) -> None: ...


class PublicationOutbox:
    """Persist intent before writes and reconcile every pending write on resume."""

    def __init__(self, directory: Path, *, clock=time.time):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.clock = clock

    def deliver(self, pages: list[Page], *, fact_manifest_sha256: str, gate_ready_at: float,
                adapter: PublicationAdapter,
                rebases: dict[str, tuple[int, str]] | None = None) -> dict:
        """Advance a batch and return per-page receipts.

        An explicit rebase pins the operator-reviewed current version and body
        digest, keyed by slot. Desired content and attachments stay immutable.
        The adapter returns canonical readback bytes and independently verified
        attachment size and digest. A missing attachment returns None.
        """
        if not re.fullmatch(r"[0-9a-f]{64}", fact_manifest_sha256):
            raise ValueError("invalid FactManifest digest")
        if not pages or not math.isfinite(gate_ready_at) or gate_ready_at > self.clock():
            raise ValueError("pages and a valid gate-ready timestamp are required")
        if len({page.slot for page in pages}) != len(pages) or len(
                {page.destination_id for page in pages}) != len(pages):
            raise ValueError("publication slots and destinations must be unique")
        if any(not page.slot or not page.destination_id or type(page.base_version) is not int
               or page.base_version < 0 for page in pages):
            raise ValueError("invalid publication target")
        receipts = []
        blocked = False
        for page in pages:
            row = self._deliver_page(page, fact_manifest_sha256, gate_ready_at, adapter,
                                     (rebases or {}).get(page.slot), blocked)
            receipts.append(row)
            blocked |= row["status"] != "VERIFIED"
        end = self.clock() if blocked else max(row["verified_at"] for row in receipts)
        return {"status": "PARTIAL_RECOVERY_REQUIRED" if blocked else "VERIFIED",
                "sla_deadline_at": gate_ready_at + 900,
                "sla_breached": end - gate_ready_at > 900, "pages": receipts}

    def _deliver_page(self, page, manifest, ready_at, adapter, rebase, blocked):
        identity = [page.slot, page.destination_id, manifest]
        key = canonical_json_digest(identity)
        path = self.directory / f"{key}.json"
        intent = {"key": identity, "body_sha256": _digest(page.body),
                  "attachments": {name: {"size": len(body), "sha256": _digest(body)}
                                  for name, body in sorted(page.attachments.items())},
                  "original_base_version": page.base_version, "gate_ready_at": ready_at}
        with interprocess_lock(path.with_suffix(".lock"), required=True):
            def save():
                strict_atomic_write_text(path, json.dumps(row, sort_keys=True, allow_nan=False))

            if path.exists():
                row = strict_json_loads(path.read_bytes())
                if isinstance(row, dict) and "intent" in row and row["intent"] != intent:
                    raise ValueError("publication intent changed for an existing key")
                if (not isinstance(row, dict) or row.get("status") not in (
                        "PENDING", "PARTIAL_RECOVERY_REQUIRED", "VERIFIED")
                        or type(row.get("base_version")) is not int
                        or not isinstance(row.get("attachments"), dict)
                        or type(row.get("put_pending")) is not bool
                        or not isinstance(row.get("rebases"), list)
                        or "published_version" not in row
                        or (row["status"] == "VERIFIED" and not (
                            type(row.get("verified_at")) in (int, float)
                            and -sys.float_info.max <= row["verified_at"] <= sys.float_info.max
                            and type(row["published_version"]) is int
                            and row.get("readback_sha256") == intent["body_sha256"]
                            and row["attachments"] == intent["attachments"]
                            and not row["put_pending"]))):
                    raise ValueError("invalid publication outbox receipt")
                if row.get("intent") != intent:
                    raise ValueError("publication intent changed for an existing key")
            else:
                row = {"intent": intent, "status": "PENDING", "base_version": page.base_version,
                       "published_version": None, "readback_sha256": None, "attachments": {},
                       "put_pending": False, "verified_at": None, "rebases": []}
                save()
            if blocked or row["status"] == "VERIFIED":
                return row
            row["status"] = "PARTIAL_RECOVERY_REQUIRED"
            save()
            try:
                current = adapter.read_page(page.destination_id)
                current_digest = _digest(current.body)
                if type(current.version) is not int or current.version < 0:
                    raise ValueError("page_version_unverified")
                published = row["published_version"]
                base = row["base_version"]
                observed_expected_version = (current.version == published if published is not None else
                                             current.version == base or (
                                                 row["put_pending"] and current.version == base + 1))
                if not (current_digest == intent["body_sha256"] and observed_expected_version):
                    if published is not None or current.version != base:
                        if rebase != (current.version, current_digest):
                            raise ValueError("page_version_conflict")
                        row["rebases"].append({"base_version": current.version,
                                               "base_sha256": current_digest})
                        row.update(base_version=current.version, published_version=None,
                                   readback_sha256=None, attachments={})
                    row["put_pending"] = True
                    save()
                    adapter.put_page(page.destination_id, row["base_version"], page.body)
                    current = adapter.read_page(page.destination_id)
                    current_digest = _digest(current.body)
                    if (type(current.version) is not int or current.version != row["base_version"] + 1
                            or current_digest != intent["body_sha256"]):
                        raise ValueError("page_readback_mismatch")
                row.update(published_version=current.version, readback_sha256=current_digest,
                           put_pending=False)
                save()
                for name, expected in intent["attachments"].items():
                    observed = adapter.read_attachment(page.destination_id, name)
                    if observed is None:
                        adapter.put_attachment(page.destination_id, name, page.attachments[name],
                                               idempotency_key=canonical_json_digest([key, name]))
                        observed = adapter.read_attachment(page.destination_id, name)
                    if (observed is None or type(observed[0]) is not int
                            or observed != (expected["size"], expected["sha256"])):
                        raise ValueError("attachment_readback_unverified")
                    row["attachments"][name] = expected
                    save()
                current = adapter.read_page(page.destination_id)
                if (type(current.version) is not int or current.version != row["published_version"]
                        or _digest(current.body) != intent["body_sha256"]):
                    raise ValueError("page_readback_mismatch")
                row.update(status="VERIFIED", verified_at=self.clock())
                row.pop("error", None)
            except (OSError, TimeoutError, RuntimeError, ValueError) as exc:
                # Adapter exceptions may carry private request details.
                known = {"page_version_unverified", "page_version_conflict", "page_readback_mismatch",
                         "attachment_readback_unverified"}
                row["error"] = str(exc) if isinstance(exc, ValueError) and str(exc) in known else "delivery_failed"
            save()
            return row
