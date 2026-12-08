"""Read-only import of legacy run archives into v2-shaped historical views."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import stat
from typing import TYPE_CHECKING, BinaryIO

import orjson

from looplab_v2.protocol import dto as d

if TYPE_CHECKING:
    from looplab.core.models import Event

DEFAULT_SIDECARS = ("task.snapshot.json", "config.snapshot.json", "task.input.json", "ui_meta.json")
MISCLASSIFICATION = "suspected_v1_finish_misclassification"


class LegacyImportError(ValueError):
    """The source cannot be interpreted as a complete legacy archive."""


@dataclass(frozen=True, slots=True)
class HistoricalAnnotation(d.FrozenDTO):
    code: str
    evidence_sequences: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class LegacyOutcome(d.FrozenDTO):
    recorded_outcome: str
    source_sequence: int
    historical_annotation: HistoricalAnnotation | None = None


@dataclass(frozen=True, slots=True)
class LegacySidecar(d.FrozenDTO):
    name: str
    sha256: str
    data: object


@dataclass(frozen=True, slots=True)
class LegacyRun(d.FrozenDTO):
    study: d.Study
    events: tuple[d.AuthorityEvent, ...]
    sidecars: tuple[LegacySidecar, ...]
    source_sha256: str
    outcomes: tuple[LegacyOutcome, ...]
    source_format: str = "looplab-v1"

    @property
    def recorded_outcome(self) -> str | None:
        return self.outcomes[-1].recorded_outcome if self.outcomes else None

    @property
    def historical_annotation(self) -> HistoricalAnnotation | None:
        return self.outcomes[-1].historical_annotation if self.outcomes else None

    @property
    def projection(self) -> d.AuthoritySnapshot:
        """A study view for comparison with the source archive, without store authority."""
        return d.AuthoritySnapshot(studies=(self.study,), namespace_id=self.study.namespace_id,
                                   cursor=d.Cursor(self.events[-1].seq))


@contextmanager
def _open_source(path: Path) -> Iterator[BinaryIO]:
    archive_flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    # Reject symlinks on platforms without O_NOFOLLOW too.
    if path.is_symlink():
        raise LegacyImportError(f"Archive member {path.name} is a symlink")
    with open(path, "rb", opener=lambda member, flags: os.open(member, flags | archive_flags)) as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise LegacyImportError(f"Archive member {path.name} must be a regular file")
        yield stream
        after = os.fstat(stream.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns,
        ):
            raise LegacyImportError(f"Archive member {path.name} changed during import")


def _read_events(path: Path) -> tuple[tuple[Event, ...], str]:
    from looplab.events.eventstore import decode_event_record

    events: list[Event] = []
    digest = sha256()
    with _open_source(path) as stream:
        for index, line in enumerate(stream, start=1):
            try:
                if not line.endswith(b"\n"):
                    raise ValueError("Incomplete event record")
                raw = orjson.loads(line)
                if not isinstance(raw, dict):
                    raise ValueError("Expected an event object")
                members = decode_event_record(raw)
                first_sequence = events[-1].seq + 1 if events else members[0].seq
                if first_sequence < 0 or any(
                    member.seq != first_sequence + offset or not member.type
                    for offset, member in enumerate(members)
                ):
                    raise ValueError("Invalid event sequence")
            except (TypeError, ValueError) as error:
                raise LegacyImportError(f"Invalid events.jsonl record on line {index}") from error
            digest.update(line)
            events.extend(members)
    if not events:
        raise LegacyImportError("events.jsonl is empty")
    return tuple(events), digest.hexdigest()


def _read_sidecars(root: Path, names: tuple[str, ...]) -> tuple[LegacySidecar, ...]:
    sidecars = []
    for name in sorted(set(names)):
        if not name or Path(name).name != name or "\\" in name or not name.endswith(".json"):
            raise LegacyImportError("Sidecar names must be direct .json archive members")
        try:
            with _open_source(root / name) as stream:
                raw = stream.read()
        except FileNotFoundError:
            continue
        try:
            sidecars.append(LegacySidecar(name, sha256(raw).hexdigest(), orjson.loads(raw)))
        except ValueError as error:
            raise LegacyImportError(f"Invalid JSON in {name}") from error
    return tuple(sidecars)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _finish_annotation(
    terminal: Event, intent: Event | None, report: Event | None,
) -> HistoricalAnnotation | None:
    if intent is None or report is None or intent.data.get("reason") != "finalized":
        return None
    if report.data.get("trigger") != "finish" or not _text(report.data.get("content")):
        return None
    scope = f"abort:{intent.seq}"
    scoped = terminal.data.get("finalize_scope") == report.data.get("finalize_scope") == scope
    unscoped_adjacent = (
        terminal.data.get("finalize_scope") is None and report.data.get("finalize_scope") is None
        and report.seq == terminal.seq - 1
    )
    if intent.seq >= min(report.seq, terminal.seq) or not (scoped or unscoped_adjacent):
        return None
    return HistoricalAnnotation(MISCLASSIFICATION, tuple(sorted((intent.seq, report.seq, terminal.seq))))


def _finish_won_cas(event: Event) -> bool:
    if "after_seq" not in event.data:
        return True
    after = event.data["after_seq"]
    try:
        return type(after) is not bool and int(after) == event.seq - 1
    except (TypeError, ValueError, OverflowError):
        return False


def _history(events: tuple[Event, ...]) -> tuple[d.StudyState, tuple[LegacyOutcome, ...]]:
    state = d.StudyState.OPEN
    outcomes: list[LegacyOutcome] = []
    pending_reports: dict[str, tuple[int, Event, Event]] = {}
    intent = report = None
    for event in events:
        data = event.data
        match event.type:
            case "resume" | "run_reopened":
                state, intent, report = d.StudyState.OPEN, None, None
                pending_reports.clear()
            case "pause" if state == d.StudyState.OPEN:
                state = d.StudyState.PAUSED
            case "run_abort" if state in (d.StudyState.OPEN, d.StudyState.PAUSED, d.StudyState.ABORTING):
                state, intent, report = d.StudyState.ABORTING, event, None
            case "report_generated":
                report = event
                scope = _text(data.get("finalize_scope"))
                if scope is not None and scope in pending_reports:
                    index, terminal, requested = pending_reports[scope]
                    annotation = _finish_annotation(terminal, requested, event)
                    if annotation is not None:
                        outcomes[index] = replace(outcomes[index], historical_annotation=annotation)
                        del pending_reports[scope]
            case "run_finished":
                if not _finish_won_cas(event):
                    # A finish CAS that lost a race was never accepted by the v1 fold.
                    continue
                outcome = (_text(data.get("recorded_outcome")) or _text(data.get("outcome"))
                           or _text(data.get("status")) or _text(data.get("reason")) or "finished")
                if outcome.lower() == "aborted":
                    state = d.StudyState.ABORTED
                    annotation = _finish_annotation(event, intent, report)
                    scope = _text(data.get("finalize_scope"))
                    if annotation is None and intent is not None and scope == f"abort:{intent.seq}":
                        pending_reports[scope] = len(outcomes), event, intent
                else:
                    state = (d.StudyState.FAILED_ADMIN if outcome.lower() in {"error", "failed", "failed_admin"}
                             else d.StudyState.COMPLETED)
                    annotation = None
                outcomes.append(LegacyOutcome(outcome, event.seq, annotation))
                intent = report = None
            case "run_loop_exited" if data.get("reason") == "aborted" and state in (
                d.StudyState.OPEN, d.StudyState.PAUSED, d.StudyState.ABORTING,
            ):
                state = d.StudyState.ABORTED
                outcomes.append(LegacyOutcome("aborted", event.seq))
    return state, tuple(outcomes)


def upcast_run(
    run_dir: str | Path, *, namespace_id: str = "legacy-v1", domain_id: str = "legacy",
    sidecar_names: tuple[str, ...] = DEFAULT_SIDECARS,
) -> LegacyRun:
    """Import a legacy archive without opening an EventStore or writing any files.

    AuthorityEvent objects use a historical event type prefix and restricted
    extension visibility. Their synthetic cursors are local to this projection.
    Original event names, payloads, and sequence numbers remain available.
    """
    if not _text(namespace_id) or not _text(domain_id):
        raise LegacyImportError("The projection needs a namespace and domain")
    root = Path(run_dir)
    try:
        events, digest = _read_events(root / "events.jsonl")
        sidecars = _read_sidecars(root, sidecar_names)
    except OSError as error:
        detail = error.strerror or type(error).__name__
        raise LegacyImportError(f"Could not read the legacy archive: {detail}") from error

    launch = next((event.data for event in events if event.type == "run_started"), {})
    identity = (_text(launch.get("run_uid")) or _text(launch.get("run_id"))
                or d.content_digest(events[0].model_dump(mode="json")))
    study_id = f"legacy-v1:{identity}"
    task_key = _text(launch.get("task_id")) or study_id
    state, outcomes = _history(events)
    study = d.Study(study_id, namespace_id, domain_id, task_key, state=state, mode="historical")
    projected = []
    for seq, event in enumerate(events, start=1):
        try:
            when = datetime.fromtimestamp(event.ts, timezone.utc) if event.ts else None
        except (OverflowError, OSError, ValueError) as error:
            raise LegacyImportError(f"Invalid timestamp for source event {event.seq}") from error
        projected.append(d.AuthorityEvent(
            d.content_digest((namespace_id, study_id, event.seq)), namespace_id,
            f"legacy.v1.{event.type}", "legacy-v1-import", event.model_dump(mode="json"), study_id,
            seq=seq, authority_class="extension", visibility_class="restricted", created_at_utc=when,
            correlation_id=event.trace_id,
        ))
    return LegacyRun(study, tuple(projected), sidecars, digest, outcomes)
