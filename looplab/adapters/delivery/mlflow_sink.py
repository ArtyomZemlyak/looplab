"""A durable EventSink queue and an independent LoopLab-to-MLflow tail process."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
import fcntl
from http.client import HTTPException
from hashlib import sha256
from importlib import import_module
import json
import logging
from math import isfinite
import os
from pathlib import Path
import sqlite3

from tempfile import NamedTemporaryFile
from threading import Event
from typing import TYPE_CHECKING, Protocol
from urllib.parse import quote, urlencode

from looplab.adapters.sqlite import connect as connect_journal
from looplab.adapters.artifacts.local_cas import sync_directory
from looplab.clients.sdk import HTTPTransport
from looplab.protocol.dto import (
    AccessContext, ActionKey, ArtifactRef, AuthorityEvent, Cursor, DeliveryBatch, DeliveryReceipt,
    canonical_json, content_digest, to_wire,
)
from looplab.protocol.errors import ErrorCode, ProtocolError

if TYPE_CHECKING:
    from looplab.adapters.delivery.outbox_publisher import PublicationJob

_LOG = logging.getLogger(__name__)


class Tracker(Protocol):
    def record(self, event: Mapping) -> None: ...


class EventObserver(Protocol):
    def record(self, event: AuthorityEvent) -> object: ...


def tracking_record(event: Mapping) -> dict:
    payload = event.get("payload", {})
    attempt = payload.get("attempt", {})
    if not isinstance(attempt, Mapping):
        attempt = {}
    metrics = payload.get("metrics", attempt.get("metrics", {}))
    if not isinstance(metrics, Mapping):
        metrics = {}
    if attempt.get("measurement_validity") == "UNVERIFIED_SELF_REPORTED":
        metrics = {f"self_reported/{key}": val for key, val in metrics.items()}
    params = payload.get("params", {})
    if not isinstance(params, Mapping):
        params = {}
    params = {**{key: attempt[key] for key in ("source_digest", "applied_config_digest", "seed") if key in attempt},
              **params}
    artifacts = payload.get("artifacts", attempt.get("artifact_refs", []))
    return {
        "metrics": {key: val for key, val in metrics.items()
                    if type(val) in {int, float} and abs(val) <= 1e308 and isfinite(val)},
        "params": {key: val for key, val in params.items() if isinstance(val, (str, bool, int, float))},
        "artifacts": artifacts if isinstance(artifacts, (list, tuple)) else [],
        "event": event,
    }


class FileTracker:
    """Offline tracker. One atomic JSON file per event, including its artifact references."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)

    def record(self, event: Mapping) -> None:
        target = self.path / (content_digest((event["namespace_id"], event["event_id"])) + ".json")
        data = canonical_json(tracking_record(event))
        staging = None
        try:
            with NamedTemporaryFile(dir=self.path, delete=False) as file:
                staging = Path(file.name)
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(staging, target)
            sync_directory(self.path)
        finally:
            if staging is not None:
                staging.unlink(missing_ok=True)


class MLflowRESTTracker:
    """Log to a configured MLflow run and its server-proxied artifact path."""

    def __init__(
        self, url: str, run_id: str, artifact_path: str, *, authorization: str | None = None,
        read_artifact: Callable[[ArtifactRef, str], bytes] | None = None,
    ) -> None:
        self.transport = HTTPTransport(url)
        if authorization:
            self.transport.headers["Authorization"] = authorization
        self.run_id = run_id
        self.read_artifact = read_artifact
        self.artifact_path = "/".join(quote(part, safe="") for part in artifact_path.strip("/").split("/"))
        if not self.artifact_path or any(part in {"", ".", ".."} for part in self.artifact_path.split("/")):
            raise ValueError("Provide the run's server-proxied artifact path")

    def record(self, event: Mapping) -> None:
        row = tracking_record(event)
        tag = content_digest((event["namespace_id"], event["event_id"]))
        created = event.get("created_at_utc")
        timestamp = int(datetime.fromisoformat(created).timestamp() * 1000) if created else 0
        metrics = [{"key": name, "value": val, "step": event["seq"], "timestamp": timestamp}
                   for name, val in row["metrics"].items()]
        params = [{"key": f"{tag}/{name}"[:250], "value": str(val)[:500]} for name, val in row["params"].items()]
        tagged = [(True, item) for item in metrics] + [(False, item) for item in params]
        for start in range(0, len(tagged), 100):
            # Keep each batch below MLflow's per-request metric and parameter limits.
            items = tagged[start:start + 100]
            reply = self.transport.request("POST", "/api/2.0/mlflow/runs/log-batch", {
                "run_id": self.run_id, "metrics": [item for metric, item in items if metric],
                "params": [item for metric, item in items if not metric],
            })
            if reply.status >= 400:
                raise OSError("MLflow rejected a tracking batch")
        artifact = self.transport.request(
            "PUT", f"/api/2.0/mlflow-artifacts/artifacts/{self.artifact_path}/{tag}.json", row, allow_empty=True,
        )
        if artifact.status >= 400:
            raise OSError("MLflow rejected the event artifact")
        if self.read_artifact is not None:
            for record in row["artifacts"]:
                if not isinstance(record, Mapping) or not isinstance(digest := record.get("sha256"), str):
                    continue
                ref = ArtifactRef(digest)
                data = self.read_artifact(ref, event["namespace_id"])
                if sha256(data).hexdigest() != ref.sha256:
                    raise OSError("Tracking artifact failed SHA-256 verification")
                reply = self.transport.request(
                    "PUT", f"/api/2.0/mlflow-artifacts/artifacts/{self.artifact_path}/blobs/{digest}",
                    data=data, allow_empty=True,
                )
                if reply.status >= 400:
                    raise OSError("MLflow rejected the content-addressed artifact")


class MLflowSink:
    """Only queue persistence runs on the caller's thread. Delivery runs in a worker."""

    def __init__(self, spool: str | Path) -> None:
        self.spool = str(spool)
        with self._db() as db:
            db.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS batches (
                    action TEXT PRIMARY KEY, digest TEXT NOT NULL, cursor INTEGER NOT NULL,
                    payload TEXT NOT NULL, delivered INTEGER
                );
                CREATE TABLE IF NOT EXISTS sent (namespace TEXT, event TEXT, PRIMARY KEY (namespace, event));
                CREATE TABLE IF NOT EXISTS tail (source TEXT PRIMARY KEY, cursor INTEGER NOT NULL);
            """)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = connect_journal(self.spool)
        try:
            db.row_factory = sqlite3.Row
            with db:
                yield db
        finally:
            db.close()

    def _enqueue(self, db: sqlite3.Connection, payload: list, cursor: int, key: ActionKey) -> DeliveryReceipt:
        digest = content_digest((payload, cursor))
        visible = [event for event in payload if event.get("visibility_class") == "normal"]
        db.execute("INSERT OR IGNORE INTO batches VALUES (?, ?, ?, ?, NULL)",
                   (key.action_id, digest, cursor, canonical_json(visible).decode()))
        row = db.execute("SELECT digest, delivered FROM batches WHERE action = ?", (key.action_id,)).fetchone()
        if row["digest"] != digest:
            raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Delivery key already binds a different batch")
        return DeliveryReceipt(
            Cursor(cursor if row["delivered"] is not None else 0), row["delivered"] or 0,
            durably_queued=row["delivered"] is None,
        )

    def deliver(self, batch: DeliveryBatch, key: ActionKey) -> DeliveryReceipt:
        """Queue safe events. A zero cursor and count indicate delivery has not completed."""
        with self._db() as db:
            # Hash the original batch as part of the idempotency key check, including suppressed events.
            return self._enqueue(db, [to_wire(event) for event in batch.events], batch.cursor.seq, key)

    def drain(self, tracker: Tracker, *, limit: int = 100) -> int:
        """Serialize external writes per spool. Remote feeds are at-least-once."""
        with open(self.spool + ".drain.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._drain(tracker, limit)

    def _drain(self, tracker: Tracker, limit: int) -> int:
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM batches WHERE delivered IS NULL ORDER BY rowid LIMIT ?", (limit,),
            ).fetchall()
        delivered = 0
        for row in rows:
            count = 0
            for event in json.loads(row["payload"]):
                if event.get("visibility_class") != "normal":
                    continue
                identity = (event["namespace_id"], event["event_id"])
                with self._db() as db:
                    sent = db.execute("SELECT 1 FROM sent WHERE namespace = ? AND event = ?", identity).fetchone()
                if sent is None:
                    tracker.record(event)
                    with self._db() as db:
                        db.execute("INSERT OR IGNORE INTO sent VALUES (?, ?)", identity)
                    delivered += 1
                count += 1
            with self._db() as db:
                db.execute("UPDATE batches SET delivered = ?, payload = '[]' WHERE action = ?", (count, row["action"]))
        return delivered

    def poll(self, transport: HTTPTransport, *, source: str, publication_schedule: EventObserver | None = None) -> int:
        """Pull one scoped HTTP event page and commit its cursor with the queued batch."""
        with self._db() as db:
            saved = db.execute("SELECT cursor FROM tail WHERE source = ?", (source,)).fetchone()
        cursor = saved["cursor"] if saved else 0
        result = transport.request("GET", "/api/events?" + urlencode({"after": cursor}))
        if error := result.error():
            raise error
        event_rows = result.body.get("items")
        next_cursor = result.body.get("next_cursor")
        if (not isinstance(event_rows, list) or not all(
            isinstance(row, dict) and isinstance(row.get("event_id"), str)
            and isinstance(row.get("namespace_id"), str) and isinstance(row.get("payload"), dict) for row in event_rows
        )
            or next_cursor is not None and not isinstance(next_cursor, dict)):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The event feed returned an invalid page")
        if not event_rows and next_cursor is None:
            return 0
        end = next_cursor.get("seq") if next_cursor is not None else event_rows[-1].get("seq")
        seqs = [row.get("seq") for row in event_rows]
        if (type(end) is not int or any(type(seq) is not int for seq in seqs)
            or end <= cursor or seqs and (seqs != sorted(set(seqs)) or seqs[0] <= cursor or end < seqs[-1])):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The event feed returned an invalid cursor")
        # A draft trigger is idempotent. Persist it before advancing the shared feed
        # cursor so a restart can resume after any interrupted schedule or spool write.
        if publication_schedule is not None:
            for row in event_rows:
                if row.get("visibility_class") != "normal":
                    continue
                try:
                    timestamp = row.get("created_at_utc")
                    created = datetime.fromisoformat(timestamp) if timestamp else None
                    event = AuthorityEvent(**{**row, "created_at_utc": created})
                except (TypeError, ValueError):
                    raise ProtocolError(
                        ErrorCode.EXECUTION_UNKNOWN, "The publication feed returned an invalid event",
                    ) from None
                publication_schedule.record(event)
        key = ActionKey(content_digest((source, cursor, end)))
        with self._db() as db:
            self._enqueue(db, event_rows, end, key)
            db.execute("""
                INSERT INTO tail VALUES (?, ?) ON CONFLICT(source)
                DO UPDATE SET cursor = excluded.cursor WHERE tail.cursor < excluded.cursor
            """, (source, end))
        return len(event_rows)

    def serve(
        self, tracker: Tracker, *, source: str | None = None, transport: HTTPTransport | None = None,
        interval_s: float = 1, stop: Event | None = None, publication_schedule: EventObserver | None = None,
        deliver_publications: Callable[[], object] | None = None,
    ) -> None:
        if ((source is None) != (transport is None) or interval_s <= 0
            or publication_schedule is not None and transport is None):
            raise ValueError("Configure both the event source and its transport, and a positive interval")
        stopping = stop or Event()
        while not stopping.is_set():
            try:
                if transport is not None and source is not None:
                    self.poll(transport, source=source, publication_schedule=publication_schedule)
            except (OSError, ProtocolError, HTTPException) as error:
                _LOG.warning("Event polling deferred (%s)", type(error).__name__)
            try:
                self.drain(tracker)
            except (OSError, ProtocolError, HTTPException) as error:
                _LOG.warning("Tracking delivery deferred (%s)", type(error).__name__)
            if deliver_publications is not None:
                try:
                    deliver_publications()
                except (OSError, ProtocolError, HTTPException) as error:
                    _LOG.warning("Publication delivery deferred (%s)", type(error).__name__)
            stopping.wait(interval_s)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spool")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--files")
    target.add_argument("--mlflow-url")
    parser.add_argument("--run-id")
    parser.add_argument("--artifact-path")
    parser.add_argument("--cas-root", help="Export referenced blobs from this scoped local CAS")
    parser.add_argument("--event-url")
    parser.add_argument("--event-socket")
    parser.add_argument("--source")
    parser.add_argument("--confluence-factory", metavar="MODULE:CALLABLE",
                        help="Load an operator-configured ConfluenceSchedule and ConfluencePublisher")
    parser.add_argument("--once", action="store_true", help="Process one event page and drain pending batches")
    options = parser.parse_args(argv)
    if options.mlflow_url and not (options.run_id and options.artifact_path):
        parser.error("--mlflow-url requires --run-id and --artifact-path")
    if bool(options.event_url or options.event_socket) != bool(options.source):
        parser.error("Use --source with --event-url or --event-socket")
    schedule = deliver_publications = None
    if options.confluence_factory:
        module, separator, factory = options.confluence_factory.partition(":")
        if not (options.source and module and separator and factory):
            parser.error("--confluence-factory needs module:callable and a scoped event source")
        from looplab.adapters.delivery.confluence_plugin import ConfluencePublisher, ConfluenceSchedule

        schedule, publisher = getattr(import_module(module), factory)()
        if (not isinstance(schedule, ConfluenceSchedule) or not isinstance(publisher, ConfluencePublisher)
            or (publisher.namespace_id, publisher.connector_id, publisher.outbox.path) !=
            (schedule.namespace_id, schedule.connector_id, schedule.outbox.path)):
            parser.error(
                "The factory must return a schedule and publisher for the same connector, namespace, and outbox",
            )

        def deliver_publications() -> tuple[PublicationJob, ...]:
            return schedule.outbox.drain(schedule.namespace_id, publisher)

    read_artifact = None
    if options.cas_root:
        if not options.mlflow_url:
            parser.error("--cas-root requires --mlflow-url")
        from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore

        store = LocalCASArtifactStore(options.cas_root)

        def read_artifact(ref: ArtifactRef, namespace: str) -> bytes:
            actor = AccessContext("mlflow-delivery", namespace, capabilities=("read",))
            with store.open(ref, None, actor) as content:
                return content.read()

    tracker = FileTracker(options.files) if options.files else MLflowRESTTracker(
        options.mlflow_url, options.run_id, options.artifact_path, authorization=os.getenv("MLFLOW_AUTHORIZATION"),
        read_artifact=read_artifact,
    )
    transport = HTTPTransport(options.event_url or "http://localhost", unix_socket=options.event_socket,
                              worker_token=os.getenv("LOOPLAB_WORKER_TOKEN")) if options.source else None
    sink = MLflowSink(options.spool)
    try:
        if options.once:
            if transport:
                sink.poll(transport, source=options.source, publication_schedule=schedule)
            sink.drain(tracker)
            if deliver_publications is not None:
                deliver_publications()
        else:
            sink.serve(tracker, source=options.source, transport=transport, publication_schedule=schedule,
                       deliver_publications=deliver_publications)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
