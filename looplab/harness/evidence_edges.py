"""Revision-fenced dependencies and repair receipts for external evidence."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from graphlib import TopologicalSorter
from pathlib import Path

from looplab.events.invalidation import propagate_withdrawals

KINDS = ("attempt", "checkpoint", "predictions", "bootstrap", "gate",
         "report_cell", "external_page_version")
REPAIR_STEPS = frozenset({
    "code_fixed", "cpu_verified", "integration_verified",
    "affected_results_recomputed", "docs_synced",
})


class EvidenceRevisionConflict(ValueError):
    """The evidence changed after the caller last read it."""


class EvidenceEdges:
    """One local SQLite ledger per evidence scope, shared by concurrent writers."""

    def __init__(self, path: Path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS evidence "
                       "(id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO evidence VALUES (1, ?)", (json.dumps({
                "evidence_revision": 0, "kinds": {}, "dependencies": {}, "withdrawals": {},
            }),))

    @contextmanager
    def _transaction(self, expected_revision: int | None, *, write: bool = False):
        with closing(sqlite3.connect(self.path)) as db, db:
            if expected_revision is not None:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT body FROM evidence WHERE id=1").fetchone()
            state = json.loads(row[0])
            if expected_revision is not None and (
                    type(expected_revision) is not int
                    or state["evidence_revision"] != expected_revision):
                raise EvidenceRevisionConflict("evidence revision changed")
            yield state
            if write:
                state["evidence_revision"] += 1
                db.execute("UPDATE evidence SET body=? WHERE id=1",
                           (json.dumps(state, allow_nan=False),))

    def snapshot(self, *, expected_revision: int | None = None) -> dict:
        with self.fenced_snapshot(expected_revision) as state:
            return state

    @contextmanager
    def fenced_snapshot(self, expected_revision: int | None):
        """Hold the evidence revision stable for a bounded local operation."""
        with self._transaction(expected_revision) as state:
            withdrawals = state["withdrawals"]
            unresolved = [subject for subject, row in withdrawals.items()
                          if row["receipts"].keys() != REPAIR_STEPS]
            yield {**state,
                    "status": propagate_withdrawals(withdrawals, state["dependencies"]),
                    "open_caveats": propagate_withdrawals(unresolved, state["dependencies"])}

    def register(self, kinds: dict[str, str], dependencies: dict[str, list[str]],
                 *, expected_revision: int) -> int:
        """Register identities and consumer-to-producer edges in one CAS operation."""
        if type(expected_revision) is not int:
            raise EvidenceRevisionConflict("expected evidence revision required")
        with self._transaction(expected_revision, write=True) as state:
            for subject, kind in kinds.items():
                if not isinstance(subject, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", subject):
                    raise ValueError("invalid evidence identity")
                if kind not in KINDS or state["kinds"].setdefault(subject, kind) != kind:
                    raise ValueError("invalid or conflicting evidence kind")
            graph = state["dependencies"]
            known = state["kinds"]
            for consumer, producers in dependencies.items():
                if consumer not in known or not isinstance(producers, list) or not producers:
                    raise ValueError("dependency requires a registered consumer and producers")
                if any(producer not in known for producer in producers):
                    raise ValueError("unregistered producer")
                graph[consumer] = sorted(set(graph.get(consumer, ())) | set(producers))
            tuple(TopologicalSorter(graph).static_order())
            for consumer, producers in graph.items():
                if any(KINDS.index(known[producer]) >= KINDS.index(known[consumer])
                       for producer in producers):
                    raise ValueError("evidence dependency points against the pipeline")
        return state["evidence_revision"]

    def revoke(self, subject: str, reason: str, *, expected_revision: int) -> int:
        from looplab.core.redact import redact_persisted_text

        if type(expected_revision) is not int:
            raise EvidenceRevisionConflict("expected evidence revision required")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("withdrawal reason required")
        with self._transaction(expected_revision, write=True) as state:
            if subject not in state["kinds"] or subject in state["withdrawals"]:
                raise ValueError("subject must be registered and not already withdrawn")
            state["withdrawals"][subject] = {
                "reason": redact_persisted_text(reason, max_chars=500), "receipts": {},
            }
        return state["evidence_revision"]

    def record_repair(self, subject: str, step: str, receipt_sha256: str,
                      *, expected_revision: int) -> int:
        if type(expected_revision) is not int:
            raise EvidenceRevisionConflict("expected evidence revision required")
        if step not in REPAIR_STEPS or not re.fullmatch(r"[0-9a-f]{64}", receipt_sha256):
            raise ValueError("valid repair step and receipt digest required")
        with self._transaction(expected_revision, write=True) as state:
            if subject not in state["withdrawals"]:
                raise ValueError("subject has no recorded withdrawal")
            receipts = state["withdrawals"][subject]["receipts"]
            if step in receipts or receipt_sha256 in receipts.values():
                raise ValueError("each repair step requires its own receipt")
            receipts[step] = receipt_sha256
        return state["evidence_revision"]
