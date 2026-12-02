"""Run read-model routes: the runs list, per-run state + SSE stream, node detail/logs/metrics,
traces, provenance, artifacts, config and cost. Handler bodies are verbatim moves from
`serve/server.py::make_app` (BACKLOG §4); captured locals now live on `srv` (AppState)."""
from __future__ import annotations

import logging

from collections import OrderedDict
import hashlib
import hmac
import json
import os
import stat
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, Optional

import anyio
import orjson
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from looplab.core.atomicio import (atomic_write_text, file_identity, same_file_entry,
                                   same_file_kind)
from looplab.core.config import (
    RUN_START_PINNED_FIELDS, Settings, run_start_pinned_disagreement, run_start_pinned_settings,
    settings_from_snapshot)
from looplab.core.node_evidence import (
    node_attempt, node_workdir, read_bounded_regular_file)
from looplab.core.models import Idea, NodeStatus, idea_field_carried
from looplab.serve.node_comparison import public_parent_comparison, public_parent_edit
from looplab.core.trace_files import (
    TraceFileIdentity, iter_bounded_trace_jsonl_lines, open_private_trace_file)
from looplab.core.run_deletion import (RunDeletionFenceError, RunDeletionStorageError, assert_run_deletion_write_allowed)
from looplab.core.run_reset import (
    RunResetFenceError, RunResetStorageError, assert_run_reset_write_allowed,
    load_run_reset_marker)
from looplab.serve.http import (
    generation_conflict, if_none_match, json_object, request_body_contract, refusal)
from looplab.events.eval_occupancy import withheld_lifecycles
from looplab.events.eventstore import (
    EventStore, EventStoreLockError, JsonlRecordInvalid,
    interprocess_lock, decode_jsonl_line, iter_event_jsonl)
from looplab.events.replay import FoldCursor, fold, fold_run_start
from looplab.events.trust_gate import (
    GATE_WRITE_APPENDED, GATE_WRITE_CONTENDED, apply_trust_gate,
)
from looplab.events.traceview import (
    TRACE_NODE_EPISODE_CAP, TRACE_PROJECTION_SCHEMA, TraceEpisodeCursorUnknown,
    trace_file_revision, trace_projection_json_bytes, unavailable_projection)
# Historical incident details omitted.
from looplab.serve.intake_notices import with_readability
from looplab.serve.artifacts import (
    _ART_MAX_BYTES, _LOG_TAIL_MAX, ART_RAW_MAX_BYTES, ArtifactPolicyUnavailable, artifact_meta,
    preview_mime, raster_mime, _artifact_exposure_policy, _artifact_file_identity, _artifact_node_id,
    _artifact_roots, _list_artifact_files)
# The paid CONCEPT-LENS subsystem is `serve/concept_lens_service.py` (doc 25 SR-04): 21 helpers,
# two ledger folds, the provider worker and the four command bodies. What stays here is the four
# route decorators with the docstrings that are their OpenAPI descriptions, and the ConceptFrame
# materializer they hand in — that one is genuinely read-model machinery, since the unpaid
# `/concepts` GET is its other consumer. The three identity-shape constants come from there too:
# one definition, imported by the router rather than restated beside it.
from looplab.serve.concept_lens_service import (
    _RUN_GENERATION_RE, _SHA256_RE,
    durable_abandon_concept_lens,
    durable_abandon_recovered_concept_lens,
    durable_derive_concept_lens,
    durable_recover_concept_lens_receipt,
)
from looplab.serve.concept_frame import (build_core as _build_concept_core, lens_request as _concept_lens_request, project_frame as _project_concept_frame)
from looplab.serve.engine_proc import _engine_liveness, reconcile_pending_resume
from looplab.serve.log_pages import (
    DEFAULT_BYTES, DEFAULT_ROWS, MAX_BYTES, MAX_ROWS, MIN_BYTES, EventLogPager)
from looplab.events.state_delta import DELTA_VERSION, diff as state_diff
from looplab.serve.protocol import (
    EXPECTED_RUN_GENERATION_FIELD, PHASE_FINALIZING, POLL_SECONDS, RUN_GENERATION_FIELD,
    SSE_DONE, SSE_STATE, SSE_STATE_DELTA)
from looplab.serve.node_activity import public_node_activity, public_node_times
from looplab.serve.public_cards import PublicCardsProjectionMetadata
# Re-exported for `tests/test_concepts_endpoint.py`, which imports it from THIS module to
# prove the endpoint's edge-collapse mirrors the fold's tiebreak.
from looplab.serve.concept_frame import folded_concepts as _folded_concepts  # noqa: F401
from looplab.serve.control_validation import agent_token_refused, run_is_external
from looplab.serve.principal import request_agent_token
from looplab.serve.run_commands import run_generation_token
from looplab.serve.run_files import run_config_thread_lock as _shared_run_config_thread_lock
from looplab.serve.reset_transaction import (
    ResetReceiptError, reconcile_run_reset_observation)

# Snapshot-derived OPERATOR stage names, memoized per run DIRECTORY + snapshot VERSION: keyed on
# (run dir, task.snapshot.json mtime_ns, size), so the normalize+validate work runs once per snapshot
# version per server process instead of on every node_logs poll (the extra stat syscall per call is
# negligible next to the parse it saves). The stat-derived key makes a rewritten/replaced snapshot
# SELF-INVALIDATE — the memo must not outlive the run: a DELETE + same-id relaunch, or a CLI re-entry
# of the run dir rewriting task.snapshot.json, changes the pipeline this panel must render. Keyed by
# the absolute run dir, not the bare run_id — distinct run roots (tests, multi-root deploys) reuse
# ids like "demo" with different snapshots. Values are TUPLES, not lists: a caller that forgets to
# copy before mutating raises instead of silently corrupting the cache. The DEVELOPER-manifest
# fallback in node_logs deliberately stays per-poll: looplab_stages.json is written mid-node by the
# Developer's STAGES phase, so it can appear between polls and differs node to node.
_OP_STAGE_NAMES: dict[tuple[str, int, int], tuple] = {}
# `node_logs` is a sync `def`, so FastAPI serves concurrent polls on threadpool threads.
# The prune below ITERATES this dict while another run's poll inserts into it, which raises
# RuntimeError('dictionary changed size during iteration') -> 500 on the live log panel; two
# same-run misses after a snapshot rewrite also both `del` the same key -> KeyError. Guard the
# read-modify-write exactly like routers/attention.py and AppState._trace_view_cache do; the
# single `.get()` hit path stays lock-free.
_OP_STAGE_NAMES_LOCK = threading.Lock()


_CONCEPT_CORE_CACHE_MAX_ENTRIES = 16
_CONCEPT_CORE_CACHE_MAX_PREFIXES_PER_SOURCE = 4
_CONCEPT_REPLAY_CACHE_MAX_SOURCES = 16
_CONCEPT_REPLAY_PREFIX_PROBE_BYTES = 4_096
_CONVERSATION_ETAG_SCHEMA = 1
# `GET /api/runs/{id}/spans/{sid}` falls back to a scan when the light span index cannot resolve
# `sid`. That fallback exists for a span appended PAST the indexed tail, which is a handful of lines
# — but `sid` is an unvalidated path param, so every bogus id took the same path and walked the whole
# (up to ~1 GB) spans.jsonl to find nothing, pinning a threadpool thread per request. The scan now
# starts at the index's coverage boundary, and this cap bounds the remaining case where there is no
# index at all (a foreign or unparseable file leaves nothing covered).
_SPAN_FALLBACK_MAX_LINES = 20_000
# Legacy /log returns the oldest-first envelopes past `since` as one flat array. Bound BOTH the row
# count AND the aggregate serialized bytes it materializes, so neither 100k envelopes nor a handful of
# very large ones can be read whole into one response (OOM). A row cap alone is not a memory cap: one
# fat event or many large events blow the list past memory even under the row limit. Both caps are
# chosen large enough that every realistic run is byte-identical to the old unbounded behaviour; only a
# pathological log is bounded, and an incremental caller pages forward by advancing `since`. The modern
# streaming-bounded transport is /log-page (per-page byte + row limits).
_LEGACY_LOG_MAX_ROWS = 100_000
_LEGACY_LOG_MAX_BYTES = 64 * 1024 * 1024        # ~64 MiB aggregate response ceiling for the flat array
# The Developer's `looplab_stages.json` as `node_logs` reads it on every poll: a manifest is a few KiB,
# so a larger file is not one and is read as absent (review 2026-09-22, SRV2-03 — it was `read_text`).
# The same bound the engine reads the manifest by (`runtime/command_eval.py::STAGE_MANIFEST_MAX_BYTES`), spelled
# here because `serve` reaches `runtime` only through deferred imports; `tests/test_candidate_cannot_redirect_engine_writes.py`
# pins the two equal.
_STAGE_MANIFEST_MAX_BYTES = 1024 * 1024


def _conversation_etag(run_id: str, node_id: int, run_generation: Optional[str],
                       attempt: int, span_cap: int, source_revision: str, *,
                       trace_run_id: str, task_id: str,
                       before: Optional[str] = None) -> str:
    """Opaque validator for one exact conversation representation.

    `source_revision` comes from SpanIndex's node/generation/window-specific full-row digests, so a
    parallel append for another node does not invalidate this node. The route identities still live
    here: the same rows requested under another run generation, attempt or settled window are a
    different selected representation and must never validate a cached payload from this one — and
    so is the same window ANCHORED somewhere else, which is why `before` is material here as well as
    inside the index's own window revision.
    """
    material = orjson.dumps({
        "schema": _CONVERSATION_ETAG_SCHEMA,
        "projection_schema": TRACE_PROJECTION_SCHEMA,
        "run_id": run_id,
        "trace_run_id": trace_run_id,
        "task_id": task_id,
        "node_id": node_id,
        "run_generation": run_generation,
        "attempt": attempt,
        "span_cap": span_cap,
        "before": before,
        "source_revision": source_revision,
    }, option=orjson.OPT_SORT_KEYS)
    digest = hashlib.sha256(b"looplab:conversation-etag:v1\0" + material).hexdigest()
    return f'W/"llconv1-{digest}"'


class MemoReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_generation: str = Field(pattern=r"^[0-9a-f]{64}$")
    purpose: Literal["scientific", "technical"]
    memo: dict


class ReadinessBindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_generation: str = Field(pattern=r"^[0-9a-f]{64}$")
    experiment_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    subject_arm: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    scope_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    node_id: int = Field(ge=0)
    attempt: int = Field(ge=0)
    path: str = Field(min_length=1, max_length=1024)
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    artifact_path: Optional[str] = Field(default=None, min_length=1, max_length=1024)
    artifact_sha256: Optional[str] = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    action_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")


class ReportFigureUpload(BaseModel):
    """`POST /api/runs/{id}/report-figures`: which artifact to attach (the `/artifact/raw` fields)."""
    root: str = Field(max_length=200)
    path: str = Field(max_length=4096)
    expected_generation: str = Field(max_length=200)
    node_id: Optional[int] = None
    attempt: Optional[int] = None
    caption: str = Field(default="", max_length=300)


class RunConfigMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_start_pinned_fields: list[str]
    snapshot_mismatch_fields: list[str]
    run_read_only_fields: list[str]


class RunConfigResponse(BaseModel):
    """Flat compatibility payload with one typed metadata member and arbitrary Settings keys."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    metadata: RunConfigMetadata = Field(alias="_looplab_config_meta")


class RunConfigUpdateRequest(BaseModel):
    """Preferred CAS-aware request envelope; legacy flat dictionaries remain accepted."""

    model_config = ConfigDict(extra="forbid")

    settings: dict[str, Any]
    expected_revision: Annotated[Optional[str], Field(pattern=r"^[0-9a-f]{64}$")] = None
    expected_generation: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class LegacyRunConfigUpdateRequest(BaseModel):
    """Compatibility body with setting keys directly at the top level."""

    model_config = ConfigDict(
        extra="allow",
        json_schema_extra={"not": {"required": ["settings"]}},
    )

    expected_revision: Annotated[Optional[str], Field(pattern=r"^[0-9a-f]{64}$")] = None
    expected_generation: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class RunConfigUpdateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    config: RunConfigResponse
    changed: list[str]
    normalized_pinned: list[str]
    trust_gate_event_appended: bool
    engine_running: bool | None


class PublicRunStateBody(BaseModel):
    """Typed Card seam inside the intentionally extensible legacy run-state object."""

    model_config = ConfigDict(extra="allow")

    cards: dict[str, dict[str, Any]]
    cards_projection: PublicCardsProjectionMetadata


class RunSourceIntegrity(BaseModel):
    """Whether the fold behind this payload saw the WHOLE event log (`eventstore.log_integrity`).

    A TYPED field on the envelope and not an additive key inside `state`, because it qualifies every
    number in the response — `event_count`, `seq`, and every node/metric/cost figure the fold derived
    — and a receipt an `extra="allow"` body could silently stop carrying is a receipt that will one
    day silently stop being sent. All four detail keys are always on the wire (null when the log is
    complete) so a client never has to distinguish "absent because healthy" from "absent because this
    server does not send it": the latter has NO `source_integrity` object at all.
    """

    model_config = ConfigDict(extra="forbid")

    complete: bool
    good_records: Optional[int] = Field(default=None, ge=0)
    corrupt_line: Optional[int] = Field(default=None, ge=1)
    dropped_lines: Optional[int] = Field(default=None, ge=0)
    unreadable: Optional[bool] = None


class ServerCodeFreshness(BaseModel):
    """Whether the PROCESS that built this payload is still running the code on disk.

    A `looplab ui` server pins its modules at import, so a fold fix merged afterwards is absent from
    every answer it gives — and absent SILENTLY, since a stale server returns 200 with a smaller
    truth. Measured on 2026-09-03: a 9-day-old process published `parent_card_id` on 0 of 34 cards
    where the tree's own projection published 17, and the question ladder drew twelve unattached
    questions from it. `serve/code_freshness.py` carries the full case.

    Required, not optional: "this server is current" and "this server is too old to have the field"
    must not arrive as the same absence — the exact rule `RunSourceIntegrity` above already follows.
    """

    model_config = ConfigDict(extra="forbid")

    stale: bool
    changed_count: int = Field(ge=0)
    changed: list[str]
    changed_truncated: bool
    files_at_boot: int = Field(ge=0)
    files_now: int = Field(ge=0)
    complete: bool


class PublicRunStateResponse(BaseModel):
    """Stable owner-state envelope; ``state`` keeps additive legacy fields discoverable at runtime."""

    model_config = ConfigDict(extra="forbid")

    state: PublicRunStateBody
    seq: int = Field(ge=-1)
    max_seq: int = Field(ge=-1)
    event_count: int = Field(ge=0)
    source_integrity: RunSourceIntegrity
    server_code: ServerCodeFreshness
    generation: Annotated[Optional[str], Field(pattern=r"^[0-9a-f]{64}$")]


def _run_config_revision(snapshot: dict) -> str:
    """Bounded opaque CAS token for one complete on-disk config snapshot."""
    canonical = json.dumps(
        snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _run_config_thread_lock(snapshot_path: Path) -> threading.Lock:
    """Compatibility seam around the shared config writer stripe."""
    return _shared_run_config_thread_lock(snapshot_path)


def _scan_span_tail(
        path: Path, sid: str, since: int,
        *, expected_identity: Optional[TraceFileIdentity] = None,
) -> Optional[dict]:
    """Find one span row by id in the bytes AFTER `since`, bounded by `_SPAN_FALLBACK_MAX_LINES`.

    `since` must be a newline boundary — the span index's `covers` is exactly that (its scan reports
    the last complete-record offset). Uses the SHARED line rule (`decode_jsonl_line`) so the two
    cannot disagree on where a damaged file stops; returns None when the id is not in the scanned
    window. The line cap is this fallback's own bound, not part of that rule."""
    try:
        # The index released its source descriptor before this compatibility scan. Bind the reopen to
        # that same inode so a path swap cannot redirect a guessed span id into another run's trace.
        with open_private_trace_file(
                path, expected_identity=expected_identity, open_file=open) as f:
            if since > 0:
                f.seek(since)
            snapshot_size = os.fstat(f.fileno()).st_size
            remaining = max(0, snapshot_size - f.tell())
            for seen, raw in enumerate(iter_bounded_trace_jsonl_lines(
                    f, size=remaining, label="span detail fallback")):
                if seen >= _SPAN_FALLBACK_MAX_LINES:
                    break                       # this compatibility fallback's own row cap
                try:
                    obj = decode_jsonl_line(raw)
                except JsonlRecordInvalid:
                    break                       # corrupt tail — stop cleanly
                if obj is None:
                    continue                    # blank line: part of the prefix, not a record
                if obj.get("span_id") == sid:
                    return obj
    except OSError:
        return None
    return None


class _ConceptFileVersion(NamedTuple):
    """The exact on-disk byte version a ConceptFrame core was folded from — read by NAME.

    Review 2026-09-22, SRV2-07. This was the flat tuple `(path, *file_identity(status))`, i.e.
    `(path, dev, ino, size, mtime_ns, ctime_ns, attrs)`, and the replay cache read the SIZE at
    position [5] — which in that layout is `st_ctime_ns`. "Same size" therefore meant "same ctime"
    (never true after a rewrite), and the tail prefix probe was anchored at a ctime-sized offset far
    past EOF, so it always read `b""`: a same-size or shrinking in-place rewrite past the first 4 KiB
    kept the OLD fold cursor and `/concepts` served concepts the log no longer held. A positional
    read of a stat tuple is only as right as the reader's memory of a layout it does not own, so the
    fields the cache reads are NAMED here and every one is derived from the stat by its owner:

      * `identity` — `atomicio.file_identity`, the WHOLE "same file AND unchanged" tuple; equality of
        two versions is equality of (path, identity), which is what every cache key compares;
      * `lineage`  — `atomicio.same_file_entry`, the replacement tier: a new inode resets the cursor;
      * `size`     — `st_size`, the durable prefix length the append test and the probes anchor on.

    `lineage` and `size` are functions of the same `stat` that produced `identity`, so they add no
    distinguishing power to equality — they only give the two reads their names.
    `tests/test_file_identity_tiers.py::test_no_positional_read_lands_on_a_stat_identity_field`
    refuses a numeric subscript on this record (or on any other identity-derived value in `serve/`).
    """
    path: str
    identity: tuple
    lineage: tuple
    size: int


def _concept_event_file_identity(path: Path) -> Optional[_ConceptFileVersion]:
    """Identity of the exact on-disk byte version a ConceptFrame core was folded from."""
    try:
        status = path.stat()
    except OSError:
        return None
    # The canonical tuple, not a hand-spelled subset of it: the version this cache key stands for
    # is "same file AND unchanged", which is `file_identity`'s exact question, and the hand-rolled
    # five fields omitted `st_file_attributes` — so a concept event file that gained a reparse point
    # kept serving the core folded from the file that was validated (doc 25 SC-11/XP-02).
    return _ConceptFileVersion(path=str(path.absolute()), identity=file_identity(status),
                               lineage=same_file_entry(status), size=int(status.st_size))


def _concept_relation_registry_identity(lens_pack: list[dict]) -> tuple[str, ...]:
    """Only the shipped relation vocabulary influences bounded core edge acceptance."""
    return tuple(sorted({relation for lens in lens_pack if isinstance(lens, dict)
                         for relation in (lens.get("rels") or []) if isinstance(relation, str)}))


class _ConceptCoreCache:
    """Small thread-safe LRU of bounded, lens-independent ConceptFrame cores.

    Keys retain generation and the relation-registry version in addition to file identity and requested
    prefix. Generation is not separately read on a hit (that would itself scan the log); instead the
    lookup matches the exact file identity + seq pair and the stored key records the generation proved
    by that folded prefix.
    """

    def __init__(self):
        self._entries: OrderedDict[tuple, dict] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, identity: _ConceptFileVersion, requested_seq: Optional[int],
            relation_registry: tuple[str, ...] = (),
            run_id: Optional[str] = None) -> Optional[dict]:
        with self._lock:
            source = identity.path
            # an append, same-path replacement, or corruption changes at least one exact
            # stat field. Drop every old version for that path before lookup so generations and damaged
            # versus authoritative prefixes cannot coexist indefinitely in this bounded cache.
            for key in [key for key in self._entries
                        if key[0].path == source and key[0] != identity]:
                del self._entries[key]
            for key in reversed(tuple(self._entries)):
                # run_id is request identity echoed in the cached core. Two legal URL
                # aliases can resolve to one events file, so sharing their source identity must not
                # make one endpoint return the other alias in its versioned response.
                if (key[0] == identity and key[1] == requested_seq
                        and key[3] == relation_registry and key[4] == run_id):
                    core = self._entries[key]
                    self._entries.move_to_end(key)
                    return core
        return None

    def put(self, identity: _ConceptFileVersion, requested_seq: Optional[int], core: dict,
            relation_registry: tuple[str, ...] = ()) -> None:
        key = (identity, requested_seq, core.get(RUN_GENERATION_FIELD), relation_registry,
               core.get("run_id"))
        with self._lock:
            self._entries[key] = core
            self._entries.move_to_end(key)
            source_keys = [existing for existing in self._entries
                           if existing[0].path == identity.path]
            while len(source_keys) > _CONCEPT_CORE_CACHE_MAX_PREFIXES_PER_SOURCE:
                del self._entries[source_keys.pop(0)]
            while len(self._entries) > _CONCEPT_CORE_CACHE_MAX_ENTRIES:
                self._entries.popitem(last=False)


class _ConceptReplaySource:
    """One path's incremental EventStore + unfinalized replay accumulator."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.store: Optional[EventStore] = None
        self.cursor = FoldCursor()
        self.identity: Optional[_ConceptFileVersion] = None
        self.divergence: Optional[dict] = None
        self.first_event = None
        self.boundary_event = None
        self.head_probe = b""
        self.tail_probe = b""
        self.users = 0

    def reset(self) -> None:
        self.store = EventStore(self.path)
        self.invalidate()

    def invalidate(self) -> None:
        self.cursor = FoldCursor()
        self.identity = None
        self.divergence = None
        self.first_event = None
        self.boundary_event = None
        self.head_probe = b""
        self.tail_probe = b""

    def probes(self, prefix_size: int) -> tuple[bytes, bytes]:
        """Read constant-size anchors from a claimed durable prefix."""
        width = min(max(0, prefix_size), _CONCEPT_REPLAY_PREFIX_PROBE_BYTES)
        try:
            with self.path.open("rb") as stream:
                head = stream.read(width)
                stream.seek(max(0, prefix_size - width))
                tail = stream.read(width)
        except OSError:
            return b"", b""
        return head, tail


class _ConceptReplayCache:
    """Bounded LRU of append-incremental event readers and fold cursors.

    A source lock covers stat-version validation, EventStore top-up, cursor extension and deep snapshot.
    Consequently concurrent GETs for one live run apply each suffix once.  Replacement, shrink,
    same-size rewrite and corruption transitions discard the raw accumulator before it can be reused.
    """

    def __init__(self):
        self._sources: OrderedDict[str, _ConceptReplaySource] = OrderedDict()
        self._lock = threading.Lock()

    def _source(self, path: Path) -> _ConceptReplaySource:
        key = str(path.absolute())
        with self._lock:
            source = self._sources.get(key)
            if source is None:
                source = _ConceptReplaySource(path)
                self._sources[key] = source
            source.users += 1
            self._sources.move_to_end(key)
            self._prune_unlocked()
            return source

    def _prune_unlocked(self) -> None:
        while len(self._sources) > _CONCEPT_REPLAY_CACHE_MAX_SOURCES:
            victim = next((key for key, source in self._sources.items() if source.users == 0), None)
            if victim is None:
                return  # all sources are in flight; the next release restores the hard idle bound
            del self._sources[victim]

    def _release(self, source: _ConceptReplaySource) -> None:
        with self._lock:
            source.users -= 1
            self._prune_unlocked()

    @staticmethod
    def _identity_requires_reset(previous: Optional[_ConceptFileVersion],
                                 current: _ConceptFileVersion) -> bool:
        if previous is None:
            return False
        # By NAME (review 2026-09-22, SRV2-07): `[1:3]`/`[5]` of the old flat tuple were meant as
        # (dev, ino) and size, and [5] was really `st_ctime_ns` — see `_ConceptFileVersion`.
        if current.lineage != previous.lineage or current.size < previous.size:
            return True
        # An append changes size. A metadata change at the SAME size is an in-place rewrite and must
        # not inherit the previous cursor even when the filesystem preserves the inode.
        return current.size == previous.size and current != previous

    def snapshot(self, path: Path, identity: _ConceptFileVersion):
        """Return ``(events, deep-finalized-state, divergence, identity-after-read)``."""
        source = self._source(path)
        try:
            with source.lock:
                reset = self._identity_requires_reset(source.identity, identity)
                if (not reset and source.identity is not None
                        and identity.size > source.identity.size
                        and source.probes(source.identity.size) != (source.head_probe, source.tail_probe)):
                    # Same-inode growth is normally append. Constant-size prefix anchors catch an in-place
                    # rewrite/replacement that grew (a case stat size alone cannot distinguish) without
                    # re-reading the whole history and accidentally extending EventStore's stale bytes.
                    reset = True
                if source.store is None or reset:
                    source.reset()
                events = source.store.read_all()
                divergence = source.store.divergence

                # EventStore independently resets its byte cache on replacement/rewrite. Guard the replay
                # cursor too: count/boundary checks cover a reset noticed between the outer stat and read.
                boundary_changed = (
                    source.cursor.event_count > len(events)
                    or (source.cursor.event_count and len(events) >= source.cursor.event_count
                        and source.boundary_event != events[source.cursor.event_count - 1])
                    or (events and source.first_event is not None and source.first_event != events[0])
                )
                # corruption changes the meaning of "complete prefix" even if no valid event
                # was added. Rebuild from the recoverable prefix on every clean<->corrupt/detail transition;
                # never reuse an authoritative cursor while merely attaching a partial-source receipt.
                if reset or boundary_changed or divergence != source.divergence:
                    source.cursor = FoldCursor()

                source.cursor.extend(events[source.cursor.event_count:])
                state = source.cursor.snapshot()
                divergence_copy = dict(divergence) if divergence is not None else None
                observed_after = _concept_event_file_identity(path)
                if observed_after == identity:
                    source.identity = identity
                    source.divergence = divergence_copy
                    source.first_event = events[0] if events else None
                    source.boundary_event = events[source.cursor.event_count - 1] if events else None
                    source.head_probe, source.tail_probe = source.probes(identity.size)
                else:
                    # The deep snapshot remains a coherent result of the bytes EventStore consumed, but
                    # it has no reusable stat identity. Discard every mutable cursor component so the
                    # retry cannot bind old events to replacement probes observed after this read.
                    source.store = None
                    source.invalidate()
                return events, state, divergence_copy, observed_after
        finally:
            self._release(source)


def _operator_stage_names(rd: Path) -> tuple:
    """Names of the OPERATOR-declared `cmd.stages` pipeline from the run's verbatim
    task.snapshot.json, vetted the way the ENGINE consumes them — () when the task declares none
    (single-command eval) or the declared list doesn't survive validation. Memoized on the snapshot's
    stat identity (see `_OP_STAGE_NAMES` above); returns an immutable tuple — callers list() it
    before mutating."""
    snap_path = rd / "task.snapshot.json"
    try:
        stt = snap_path.stat()
    except OSError:
        return ()   # engine still starting (snapshot not written yet) — don't memoize a transient miss
    # `file_identity` rather than (mtime_ns, size): a snapshot REPLACED by a reset keeps the memo
    # otherwise, and stage names decide how a node's pipeline is read (doc 25 SC-11).
    key = (str(rd), *file_identity(stt))
    cached = _OP_STAGE_NAMES.get(key)
    if cached is not None:
        return cached
    names: tuple = ()
    try:
        from looplab.adapters.tasks import normalize_task
        from looplab.runtime.command_eval import validate_stages
        snap = json.loads(snap_path.read_text("utf-8"))
        es = (normalize_task(snap) if isinstance(snap, dict) else {}).get("eval") or {}
        if es.get("stages"):
            # ENGINE PARITY (Engine._resolve_stages): the engine re-runs the shared validator over
            # the snapshot's stages (an old/hand-edited snapshot bypasses pydantic) and on ANY error
            # falls back to the Developer-manifest + protected-`score` path — mirror it exactly, or
            # this panel would render phantom stage bands for a pipeline the engine never ran AND
            # miss the manifest stages it actually did run.
            clean, err = validate_stages(es["stages"], allow_env=True)
            if err is None:
                names = tuple(str(s["name"]) for s in clean)
    except Exception:  # noqa: BLE001 - no/foreign/kind-less snapshot -> fall back to the manifest
        names = ()
    # Prune this run dir's entries for OLDER snapshot versions before inserting, so the dict stays
    # bounded per run (a rewrite would otherwise leave one dead entry behind per version).
    with _OP_STAGE_NAMES_LOCK:
        for stale in [k for k in _OP_STAGE_NAMES if k[0] == key[0]]:
            _OP_STAGE_NAMES.pop(stale, None)
        _OP_STAGE_NAMES[key] = names
    return names


def _encode_state_frame(payload: dict, last_payload: Optional[dict], same_generation: bool,
                        generation, event_count) -> tuple[str, str, dict]:
    """ONE SSE state frame: `(event kind, data body, the connection's own copy of the payload)`.

    Pure CPU over the whole payload — `json.dumps` of it, the delta against the connection's
    previous frame (`events/state_delta.py::diff`), and the `json.loads` that gives the connection
    its private copy — so the stream runs it on a WORKER thread (review 2026-09-22, SRV2-06). Inline
    in the async generator it ran ON the event loop: 199 ms per tick per connection at a 3.1 MB
    payload, during which every other request and every other stream in the process waited.

    THE DELTA FRAME (doc 52 row 29). Until 2026-09-06 every tick re-sent the whole folded state, so
    one long-lived tab received O(events × state) bytes and the server repeated whole-state encoding
    per tick. A frame after the first on a connection is a delta against the payload that connection
    last sent, keyed on that payload's seq, and only when it is smaller than the snapshot; a
    generation change sends the full frame. The client applies it to the exact snapshot it holds and
    reconnects for a full frame on any mismatch (`ui/src/stateDelta.js`).
    """
    full = json.dumps(payload)
    kind, body = SSE_STATE, full
    if last_payload is not None and same_generation:
        delta = {"version": DELTA_VERSION, "base_seq": last_payload["seq"],
                 "seq": payload["seq"], RUN_GENERATION_FIELD: generation,
                 "event_count": event_count,
                 "ops": state_diff(last_payload, payload)}
        encoded = json.dumps(delta)
        if len(encoded) < len(full):
            kind, body = SSE_STATE_DELTA, encoded
    return kind, body, json.loads(full)


class ResearchNoticeDispositionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_generation: str = Field(pattern=r"^[0-9a-f]{64}$")
    command_id: str = Field(pattern=r"^cmd_[0-9a-f]{32}$")
    notice_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    action_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    disposition: Literal["unreviewed", "reviewed", "resolved"]
    reason: str = Field(default="", max_length=500)


class ExternalLessonBody(BaseModel):
    """Agent-authored conclusion; scope and evidence signatures are derived by the server."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_generation: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    action_id: str = Field(min_length=1, max_length=160)
    statement: str = Field(min_length=1, max_length=1000)
    outcome: Literal["supported", "tested", "abandoned", "failed", "refuted", "noted"]
    role: Literal["researcher", "developer", "shared"] = "shared"
    evidence: list[StrictInt] = Field(min_length=1, max_length=32)
    confidence: float = Field(default=0.6, ge=0, le=1)


class ExternalSkillBody(BaseModel):
    """A technique from an existing measured lesson, never a client-authored promotion."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_generation: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    action_id: str = Field(min_length=1, max_length=160)
    lesson_action_id: str = Field(min_length=1, max_length=160)
    body: str = Field(min_length=1, max_length=16000)
    external_source: dict[str, Any] | None = None
    validation_code: str | None = Field(default=None, min_length=1, max_length=32000)
    excluded_terms: list[str] | None = Field(default=None, max_length=32)
    exclusion_review: str | None = Field(default=None, min_length=1, max_length=1000)


class ExternalDecisionBody(BaseModel):
    """A reviewed, idea-bound decision at the current node count."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_generation: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    action_id: str = Field(min_length=1, max_length=160)
    phase_id: Literal["novelty", "foresight", "candidate_ranking", "strategy"]
    idea: dict[str, Any]
    decision: Literal["submit", "reject"]
    alternatives: list[dict[str, Any]] = Field(default_factory=list, max_length=63)
    implementations: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    selected_index: int = Field(default=0, ge=0, le=63)
    reason: str = Field(min_length=1, max_length=1200)
    prior_node_ids: list[StrictInt] = Field(default_factory=list, max_length=32)
    alternatives_summary: str = Field(default="", max_length=1200)
    information_gain: str = Field(default="", max_length=1200)
    not_applicable_reason: str = Field(default="", max_length=1200)


class ExternalReviewBody(BaseModel):
    """Evidence-aware review of one configured run-end knowledge cycle."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_generation: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    action_id: str = Field(min_length=1, max_length=160)
    phase_id: Literal["concept_merge", "claim_curation", "task_facets",
                      "concept_ratification", "lessons", "skill_candidates"]
    decision: Literal["completed", "no_applicable_action"]
    reason: str = Field(min_length=12, max_length=1200)
    evidence: list[StrictInt] = Field(default_factory=list, max_length=32)
    action_ref: str = Field(default="", max_length=160)


class ResultCommentaryBody(BaseModel):
    """External interpretation of a server-issued completion receipt; no metric writes."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_generation: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    action_id: str = Field(min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$")
    receipt_id: str = Field(pattern=r"^(run|node:[0-9]+:[0-9]+)$", max_length=100)
    evidence_token: str = Field(pattern=r"^[0-9a-f]{64}$")
    summary: str = Field(min_length=1, max_length=700)


class ExternalCheckpointAnswer(BaseModel):
    """One live evaluation decision; checkpoint_id identifies the observed stage/tick."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_generation: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    checkpoint_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    action_id: str = Field(min_length=1, max_length=160)
    verdict: Literal["proceed", "inconclusive", "fail", "continue", "watch", "abort",
                     "extend", "stop"]
    failure_kind: str = Field(default="", max_length=80)
    reason: str = Field(min_length=1, max_length=1200)


class ExternalHypothesisReview(BaseModel):
    """Merge live pure beliefs, or record an explicit no-merge review of this board."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_generation: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    expected_board_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    action_id: str = Field(min_length=1, max_length=160)
    decision: Literal["merge", "no_merge"]
    canonical: str = Field(default="", max_length=256)
    aliases: list[str] = Field(default_factory=list, max_length=32)
    statement: str = Field(default="", max_length=600)
    reason: str = Field(min_length=12, max_length=1200)


class ExternalVerifierMember(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node_id: StrictInt = Field(ge=0)
    generation: StrictInt = Field(ge=0)
    evidence_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    samples: list[StrictBool] = Field(min_length=1, max_length=32)


class ExternalVerifierBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_generation: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    action_id: str = Field(min_length=1, max_length=160)
    members: list[ExternalVerifierMember] = Field(min_length=2)


class ExternalValueMember(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)
    node_id: StrictInt = Field(ge=0)
    generation: StrictInt = Field(ge=0)
    value: float = Field(ge=0, le=1)
    rationale: str = Field(min_length=12, max_length=240)

    @field_validator("value", mode="before")
    @classmethod
    def _reject_boolean_value(cls, value):
        if isinstance(value, bool):
            raise ValueError("headroom must be a number")
        return value


class ExternalValueBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_generation: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    expected_evidence_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    action_id: str = Field(min_length=1, max_length=160)
    estimates: list[ExternalValueMember] = Field(min_length=1, max_length=6)


class OperatorNoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_generation: str = Field(pattern=r"^[0-9a-f]{64}$")
    action_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    task_family: str = Field(min_length=1, max_length=128)
    note: str = Field(min_length=1, max_length=4000)


class NoveltyPreviewBody(BaseModel):
    """Candidate idea to compare with the current run; this call never admits it."""

    model_config = ConfigDict(extra="forbid")
    expected_generation: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    idea: dict[str, Any]


def build_router(srv) -> APIRouter:
    router = APIRouter()
    log_pages = EventLogPager()
    _run_dir = srv.run_dir

    def _trace_unavailable(**shape) -> dict:
        """Keep every trace read-failure envelope on one truthful, versioned contract."""
        return {"schema": TRACE_PROJECTION_SCHEMA, **shape,
                "projection": unavailable_projection()}

    def _trace_response(payload: dict) -> Response:
        """Bypass recursive framework encoding for topology-preserving trace projections."""
        return Response(trace_projection_json_bytes(payload), media_type="application/json")

    def _assert_trace_reset_clear(rd: Path) -> None:
        """Refuse a trace snapshot while Replay is between archived sidecars and new events."""
        try:
            marker = load_run_reset_marker(rd)
        except RunResetStorageError as exc:
            raise HTTPException(503, {
                "code": "reset_fence_unavailable",
                "message": "Replay ownership cannot be inspected safely for this trace read.",
            }) from exc
        if marker is not None:
            raise HTTPException(409, {
                "code": "run_reset_in_progress",
                "expected_generation": marker.get("expected_generation"),
                "operation_id": marker.get("operation_id"),
                "message": "The run is being replayed; its trace snapshot is temporarily unavailable.",
                "remediation": "Wait for this Replay operation to settle, then reload run state.",
            })

    def _begin_trace_read(rd: Path, expected_generation: Optional[str], *,
                          reading: str = "trace evidence", subject: str = "its trace") -> str:
        """Capture the run identity that owns a trace-sidecar read.

        Trace files are not part of the event fold, so a reset/replacement can otherwise publish
        generation-A bytes in a generation-B screen.  Every trace projection uses this same
        before/after CAS in addition to the durable reset marker.

        `reading`/`subject` are the only things that ever differed between the FIVE hand-written
        copies of this ladder — they are live HTTP contract text, so they are parameters rather than
        a reason to keep copies. What must not drift is everything else: the absent-fence probe, the
        generation shape check and the CAS. CLAUDE.md records `_warm_directory_lookup` taking those
        probes from a 1,714 ms median to 11 ms; that landed in the helper and silently missed four
        routes, including the two hottest polls.
        """
        _assert_trace_reset_clear(rd)
        if (expected_generation is not None
                and _RUN_GENERATION_RE.fullmatch(expected_generation) is None):
            raise HTTPException(400, {
                "code": "invalid_run_generation",
                "message": "expected_generation must be the exact generation from run state.",
                "remediation": f"Reload the run before reading {reading}.",
            })
        # The READ spelling: an unreadable log is the coded 503, never a "" that reads as a reset
        # (review 2026-09-22, SRV2-04) — see `run_commands.py::readable_event_records`.
        generation = srv.commands.readable_run_generation(rd)
        if expected_generation is not None and generation != expected_generation:
            raise generation_conflict(
                f"The run was reset or replaced before {subject} was read.",
                expected=expected_generation, current=generation or None,
                remediation="Reload run state and request the current generation.")
        return generation

    def _finish_trace_read(rd: Path, before_generation: str,
                           expected_generation: Optional[str]) -> str:
        """Complete the trace-sidecar lifecycle CAS after the potentially slow projection."""
        _assert_trace_reset_clear(rd)
        generation = srv.commands.readable_run_generation(rd)
        if (generation != before_generation
                or (expected_generation is not None
                    and generation != expected_generation)):
            raise generation_conflict(
                "The run was reset or replaced while its trace was being read.",
                expected=expected_generation or before_generation or None,
                current=generation or None,
                remediation="Reload run state and request the current generation.")
        return generation
    _base_state_payload = srv.state_payload

    def _state_payload(rd: Path, upto_seq: Optional[int] = None) -> dict:
        """Serve state and reconcile only the exact durable reset operation that owns its marker."""
        if upto_seq is not None:
            return _base_state_payload(rd, upto_seq)
        try:
            marker = load_run_reset_marker(rd)
        except RunResetStorageError:
            # Reads remain available when ownership storage is damaged; every writer still fails
            # closed on the same marker. Do not make a diagnostic state request destructive.
            marker = None
        if marker is not None:
            try:
                # Reconcile before folding so a request that waited behind Replay cannot publish a
                # generation-A payload after generation B has already committed.
                # ONE NON-BLOCKING TRY, never a wait (review 2026-09-22, SRV2-08). Six GETs reached
                # this helper (`/state`, the SSE stream, and every node-evidence poll through
                # `_cached_node_attempt` — which reads `srv.trace_facts` since SRV2-05, after
                # `_begin_trace_read` has refused a marked run), and the default acquire budget is
                # 60 s: with a marker on disk and a writer holding the run, `/state` blocked for the
                # whole budget. The lock only ever guarded THIS cleanup — the fold below runs
                # outside it either way — and the writer that holds it is the owner that completes
                # the observation (or the next uncontended read does), so a contended read skips
                # it: `sequence` fails closed with a 503 at once, which the handler below already
                # treats as "not now".
                with srv.commands.sequence(rd, timeout=0):
                    reconcile_run_reset_observation(srv, rd)
            except (HTTPException, OSError, ResetReceiptError, RunResetStorageError):
                # The exact POST remains the recovery authority while observation is incomplete.
                pass
        return _base_state_payload(rd, upto_seq)
    concept_core_cache = _ConceptCoreCache()
    concept_replay_cache = _ConceptReplayCache()

    def _materialize_concept_core(rd: Path, run_id: str, requested_seq: Optional[int],
                                  lens_pack: list[dict]) -> dict:
        """Fold one stable event-file snapshot and cache only its bounded ConceptFrame core."""
        path = rd / "events.jsonl"
        relation_registry = _concept_relation_registry_identity(lens_pack)

        def _from_snapshot(events, current_state, source_divergence):
            if not events:
                # No events is TWO facts (review 2026-09-22, SRV2-04): an empty log, or one that
                # exists and cannot be read — `EventStore.read_all` answers both with an empty
                # prefix. The second is the coded 503 every other per-run read gives; only the
                # first is "no durable generation yet". The strict read decides, and raises.
                srv.commands.readable_run_generation(rd)
                raise HTTPException(409, {
                    "code": "run_generation_unavailable",
                    "message": "The run has no durable generation identity.",
                    "remediation": "Wait for run_started, then refresh concepts.",
                })
            projected = (events if requested_seq is None
                         else [event for event in events if event.seq <= requested_seq])
            generation = run_generation_token(projected)
            max_seq = max((event.seq for event in events), default=-1)
            captured_seq = max((event.seq for event in projected), default=-1)
            return _build_concept_core(
                (current_state if requested_seq is None else fold(projected)),
                run_id=run_id, lens_pack=lens_pack,
                generation=generation, requested_seq=requested_seq,
                captured_seq=captured_seq, max_seq=max_seq,
                source_divergence=source_divergence)

        # A read raced by an append/replacement is still a coherent prefix, but it has no stat identity
        # we can safely reuse. Retry a few times for a cacheable stable view, then serve one uncached
        # coherent snapshot rather than delaying a busy live run indefinitely.
        for _attempt in range(3):
            identity = _concept_event_file_identity(path)
            if identity is not None:
                cached = concept_core_cache.get(
                    identity, requested_seq, relation_registry, run_id=run_id)
                if (cached is not None
                        and _concept_event_file_identity(path) == identity):
                    return cached
                events, state, divergence, after = concept_replay_cache.snapshot(path, identity)
            else:
                # A transient stat failure has no trustworthy cache key. Keep this attempt isolated:
                # installing it into the persistent cursor could bind generation-A bytes to generation B.
                source = EventStore(path)
                events = source.read_all()
                state = fold(events)
                divergence = source.divergence
                after = _concept_event_file_identity(path)
            # equality is required even when the first stat failed. Treating
            # ``None -> identity B`` as stable could cache bytes read from replaced generation A
            # under B's identity and poison every later hit until the file changed again.
            if after != identity:
                continue
            core = _from_snapshot(events, state, divergence)
            if identity is not None:
                concept_core_cache.put(after, requested_seq, core, relation_registry)
            return core

        # Three moving identities mean we cannot prove the shared cursor corresponds to any one stat
        # version (a reset/rewrite may look like growth during the race). Re-read and fold one isolated
        # recoverable prefix; it remains uncached, so no uncertain identity can poison later requests.
        source = EventStore(path)
        events = source.read_all()
        return _from_snapshot(events, fold(events), source.divergence)

    # ------------------------------------------------------------------ runs list
    # File identity is part of the signature: reset replaces events.jsonl and can preserve both
    # content metadata fields, so size+mtime alone can return generation A's summary for generation B.


    # `list_runs_membership` and `_run_summaries` are `AppState.run_membership()` /
    # `AppState.run_summaries()` now (doc 25 SR-12) — real methods rather than attributes this
    # router assigned onto the bag for `routers/reports.py` to read back.


    @router.get("/api/runs")
    def list_runs():
        out = srv.run_summaries()
        root = srv.root
        # Overlay project membership (kept OUT of the summary cache — assignments change
        # independently of the event log, so a finished/cached run can still be re-filed).
        pdata = srv.projects.load()
        assignments, labels = pdata["assignments"], pdata.get("labels", {})
        st_assign = pdata.get("supertask_assignments", {})
        # engine_running is a live fact (lock probe), so it stays OUT of the mtime-keyed summary cache —
        # a zombie's events.jsonl is unchanged, yet its liveness flips the instant its engine dies.
        def _alive(rd, resume_pending: bool):
            alive = _engine_liveness(rd)
            # P1-1 on-load reconcile: any not-alive run may carry an unserved durable resume. This
            # includes request-after-run_finished (an inject/reopen that hit the old finalization
            # tail); reconcile_pending_resume itself rejects ordinary finished runs with no pending
            # request. The detached re-spawn appears as running on the next refresh.
            if alive is False and resume_pending:
                try:
                    reconcile_pending_resume(
                        rd, cancel_event=srv.resume_cancel,
                        launch_env=lambda: srv.settings.launch_env_for_run(rd),
                        spawn_inflight=srv.commands.spawn_inflight)
                except Exception:  # noqa: BLE001 — recovery is best-effort; never break the run list
                    pass
            return alive
        return [{**s, "project_id": assignments.get(s["run_id"]),
                 "label": labels.get(s["run_id"]),
                 "supertask_id": st_assign.get(s["run_id"]),
                 "engine_running": _alive(
                     root / s["run_id"], bool(s.get("resume_pending")))} for s in out]

    @router.get("/api/campaign-runs")
    def list_campaign_runs():
        """The runs inside the root's CAMPAIGN folders (`<root>/<folder>/<run>`, doc 70 70.1), grouped
        by folder, as the run list's own rows. READ-ONLY: a nested run is not addressable by the
        per-run routes yet (one path segment, `AppState.run_dir`'s direct-child rule), so each folder
        carries `run_root`, the path `looplab ui --run-root` serves as a root where its runs are.
        Liveness is the same lock probe `/api/runs` overlays; unlike there, nothing is reconciled or
        spawned — a list GET that could start an engine inside a campaign would be a new write."""
        view = srv.campaign_runs()
        return {**view, "folders": [
            {**folder, "runs": [{**row, "engine_running": _engine_liveness(
                Path(folder["run_root"]) / row["run_id"])} for row in folder["runs"]]}
            for folder in view["folders"]]}

    # Late-bind the runs list WITH its live-fact overlay. The cross-run scope reports it was bound
    # for read `srv.run_membership()` now — a report GET must not probe every run's lock (doc 25
    # SR-12) — so this has no production consumer left; `serve/router_wiring.py` records that as an
    # explicit empty consumer tuple, and its source scan turns a NEW reader into a registry update
    # rather than another unwritten cross-router protocol.
    srv.list_runs_fn = list_runs

    # ------------------------------------------------------------------ state + time-travel
    @router.get("/api/runs/{run_id}/state", response_model=PublicRunStateResponse)
    def get_state(run_id: str, seq: Optional[int] = None, observe_only: bool = False):
        """Return the bounded public run state.

        ``state.cards`` remains the backwards-compatible mapping; ``state.cards_projection`` carries
        its collection and per-card completeness receipts. Historical ``seq`` reads use the same wire
        projection as the live state, SSE, and review surfaces.
        ``observe_only`` bypasses reconciliation of an operator's pending reset for diagnostic reads.
        It may observe an unfinished reset; subsequent evidence reads still need the generation fence.
        """
        if observe_only:
            return _base_state_payload(_run_dir(run_id), seq)
        return _state_payload(_run_dir(run_id), seq)

    @router.post("/api/runs/{run_id}/research-memo-review")
    def post_research_memo_review(run_id: str, body: MemoReviewRequest):
        """Advisory feedback on a draft research memo; this read does not publish or gate work."""
        from looplab.harness.journals import read_event_source
        from looplab.harness.research_quality import review_memo
        events = read_event_source(_run_dir(run_id))
        if run_generation_token(events) != body.expected_generation:
            raise HTTPException(409, "run generation changed")
        return {"generation": body.expected_generation, **review_memo(body.memo, purpose=body.purpose)}

    @router.get("/api/runs/{run_id}/external-telemetry")
    def get_external_telemetry(run_id: str, response: Response,
                              expected_generation: str = Query(..., pattern=r"^[0-9a-f]{64}$"),
                              offset: int = Query(0, ge=0, le=1_000_000),
                              limit: int = Query(20, ge=1, le=20),
                              expected_prefix: str | None = Query(None, pattern=r"^[0-9a-f]{64}$")):
        """Sanitized revision/usage receipts, separate ledgers and explicit unknown coverage.

        Provider observations are supplied client-adapter receipts, not independent billing
        attestation. Continue only on the returned prefix_digest; a changed receipt set requires
        restarting the first page. This read never runs a model or reconciles a command.
        """
        from looplab.harness.journals import read_event_source
        from looplab.harness.telemetry import project
        from looplab.events.run_generation import run_generation_token
        from looplab.events.replay import fold
        events = read_event_source(_run_dir(run_id))
        if run_generation_token(events) != expected_generation:
            raise HTTPException(409, "run generation changed")
        result = project(events, fold(events), expected_generation, offset=offset, limit=limit, include_items=True)
        if expected_prefix is not None and expected_prefix != result["prefix_digest"]:
            raise HTTPException(409, {"code": "external_telemetry_changed", "message": "Restart the first receipt page explicitly."})
        response.headers["Cache-Control"] = "no-store"
        return result

    @router.get("/api/runs/{run_id}/research-briefing")
    def get_research_briefing(run_id: str, response: Response,
                              expected_generation: str = Query(..., pattern=r"^[0-9a-f]{64}$"),
                              language: Literal["en", "ru"] = Query("en")):
        """Current bounded research and action context; observations do not grant authority."""
        from looplab.harness.briefing import snapshot
        response.headers["Cache-Control"] = "no-store"
        result = snapshot(_run_dir(run_id), expected_generation, language=language, root=srv.root)
        from looplab.serve.mirror_supervisor import mirror_view, mirror_diagnostic
        result["mirror"] = mirror_diagnostic(mirror_view(srv.root, getattr(srv, "run_mirror", None)))
        return result

    @router.get("/api/runs/{run_id}/research-notices")
    def get_research_notices(run_id: str, response: Response,
                             expected_generation: str = Query(..., pattern=r"^[0-9a-f]{64}$"),
                             offset: int = Query(0, ge=0, le=10000), limit: int = Query(20, ge=1, le=20)):
        """Read bounded saved command notices; missing historical notices remain unknown."""
        from looplab.serve.research_notices import snapshot
        response.headers["Cache-Control"] = "no-store"
        return snapshot(srv, _run_dir(run_id), expected_generation, offset, limit)

    @router.post("/api/runs/{run_id}/research-notices")
    def post_research_notice(run_id: str, body: ResearchNoticeDispositionBody):
        """Record an optional self-attested notice disposition, without creating a gate."""
        from looplab.serve.research_notices import record
        return record(srv, _run_dir(run_id), body)

    @router.get("/api/runs/{run_id}/report/versions/{seq}/metric-bindings")
    def get_report_metric_bindings(run_id: str, seq: int, response: Response,
                                   expected_generation: str = Query(..., pattern=r"^[0-9a-f]{64}$")):
        """Resolve report references to matching native per-query upload metadata."""
        from looplab.harness.report_bindings import snapshot
        response.headers["Cache-Control"] = "no-store"
        return snapshot(_run_dir(run_id), expected_generation, seq, root=srv.root)

    @router.get("/api/runs/{run_id}/profile-measurements")
    def get_profile_measurements(run_id: str, response: Response,
                                 expected_generation: str = Query(..., pattern=r"^[0-9a-f]{64}$"),
                                 offset: int = Query(0, ge=0, le=1000000),
                                 limit: int = Query(10, ge=1, le=10)):
        """Read declared profile keys from current node measurements without recomputation."""
        from looplab.harness.profile_measurements import snapshot
        response.headers["Cache-Control"] = "no-store"
        return snapshot(_run_dir(run_id), expected_generation, offset, limit, root=srv.root)

    @router.get("/api/runs/{run_id}/research-export")
    def get_research_export(run_id: str, response: Response,
                            expected_generation: str = Query(..., pattern=r"^[0-9a-f]{64}$"),
                            report_seq: list[int] = Query(default=[]),
                            question_card_id: str | None = Query(default=None, min_length=1, max_length=160)):
        """Export a bounded campaign overview and selected sanitized report versions."""
        from looplab.harness.research_export import export
        from looplab.harness.rulepacks import RulepackValidationError, resolve_rulepack_for_run
        response.headers["Cache-Control"] = "no-store"
        rd = _run_dir(run_id)
        try:
            rp_info = resolve_rulepack_for_run(srv.root, rd)
        except RulepackValidationError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc), "defects": exc.defects}) from exc
        return export(
            rd,
            expected_generation,
            report_seq,
            question_card_id,
            root=srv.root,
            rulepack=rp_info.get("rulepack"),
            extra_dependencies=rp_info.get("extra_dependencies"),
        )

    @router.get("/api/runs/{run_id}/research-map")
    def get_research_map(run_id: str, response: Response,
                         expected_generation: str = Query(...),
                         offset: int = Query(0, ge=0, le=1000000),
                         limit: int = Query(20, ge=1, le=100),
                         collections: list[str] = Query(default=[]),
                         cursors: str | None = Query(default=None, max_length=2048),
                         max_bytes: int = Query(65536, ge=4096, le=65536),
                         max_items: int = Query(40, ge=1, le=100)):
        """Bounded read-only map of registered experiments, node references and reports."""
        from looplab.harness.research_map import snapshot
        if _RUN_GENERATION_RE.fullmatch(expected_generation) is None:
            raise HTTPException(400, "expected_generation must be a SHA-256 token")
        response.headers["Cache-Control"] = "no-store"
        import json
        try:
            decoded = json.loads(cursors) if cursors is not None else None
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, {"code": "invalid_research_map_cursor"}) from exc
        return snapshot(_run_dir(run_id), expected_generation, offset, limit, root=srv.root,
                        collections=collections or None, cursors=decoded,
                        max_bytes=max_bytes, max_items=max_items)

    @router.get("/api/runs/{run_id}/work-claims")
    def get_work_claims(run_id: str, response: Response,
                        expected_generation: str = Query(..., pattern=r"^[0-9a-f]{64}$"),
                        peer: list[str] = Query(default=[]),
                        max_bytes: int = Query(65536, ge=4096, le=65536)):
        """Read authored work declarations of selected same-task peers; no exclusivity or launch gate."""
        from looplab.harness.work_claims import snapshot
        response.headers['Cache-Control'] = 'no-store'
        return snapshot(srv.root, _run_dir(run_id), run_id, expected_generation, peer, max_bytes)

    @router.get("/api/runs/{run_id}/research-workflow")
    def get_research_workflow(run_id: str):
        """Canonical external research process; this read grants no execution authority."""
        from importlib.resources import files
        _run_dir(run_id)  # Use the same access and existence boundary as other run reads.
        guide = files("looplab.harness").joinpath("external-research-workflow.md")
        return {"version": 1, "markdown": guide.read_text(encoding="utf-8")}

    @router.get("/api/runs/{run_id}/harness-contract")
    def get_harness_contract(run_id: str):
        """Effective choices and enforced task constraints for this run incarnation."""
        from looplab.adapters.tasks import load_task
        from looplab.harness.obligations import run_obligations
        from looplab.harness.snapshot_settings import read_harness_settings

        rd = _run_dir(run_id)
        events = EventStore(rd / "events.jsonl").read_all()
        generation = run_generation_token(events)
        if not generation:
            raise HTTPException(409, "run has not started")
        try:
            settings = read_harness_settings(rd)
            task = load_task(rd / "task.snapshot.json", existing_run=True)
        except (OSError, ValueError, KeyError) as exc:
            raise refusal("config_snapshot_unreadable") from exc
        return run_obligations(task, settings, generation=generation)

    @router.get("/api/runs/{run_id}/harness-identity")
    def get_harness_identity(run_id: str, response: Response):
        """Bounded identity discovery; reads no broad state projection and starts no work."""
        from looplab.harness.connection import snapshot
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "X-LoopLab-Token, Authorization"
        return snapshot(_run_dir(run_id), root=srv.root)

    @router.get("/api/runs/{run_id}/harness-handoff")
    def get_harness_handoff(run_id: str, response: Response,
                            expected_generation: str = Query(...)):
        """Credential-free connection context for an already launched external run.

        Server paths and task edit constraints are read from this run's snapshots.
        A configured token or live engine is not proof of an agent connection.
        """
        from looplab.harness.handoff import snapshot
        if _RUN_GENERATION_RE.fullmatch(expected_generation) is None:
            raise HTTPException(400, "expected_generation must be a SHA-256 token")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "X-LoopLab-Token, Authorization"
        try:
            return snapshot(_run_dir(run_id), expected_generation,
                            credential_configured=srv.harness_auth_configured,
                            owner_login=bool(getattr(srv, "owner_auth_enabled", False)), root=srv.root)
        except OSError as exc:
            raise refusal("event_log_unreadable") from exc

    @router.get("/api/runs/{run_id}/harness-progress")
    def get_harness_progress(run_id: str, request: Request, response: Response,
                             expected_generation: str = Query(...),
                             offset: int = Query(0, ge=0, le=1_000_000),
                             limit: int = Query(20, ge=1, le=100),
                             brief: bool = Query(False),
                             language: Literal["en", "ru"] = Query("en")):
        """Live external obligations, pending questions and paged decision histories.

        The three sidecar histories are independent durable sources. Each has
        its own total and source-health receipt; the event_seq identifies the
        measured prefix used to mark old reviews as superseded.
        brief=true omits history bodies and checkpoint observations while retaining
        the shared next step, source health, counts and detail read references.
        execution separates recorded node activity from the last-read engine lock
        probe; agent connection is not measured. This read starts no work.
        language selects only next-step wording from the same decision branches;
        obligation identities, verdicts and read/action references are unchanged.
        agent_activity records every successful run request (read or write) made with the
        scoped harness credential in this UI process. Owner/browser reads do not refresh
        it. Two minutes of silence is quiet activity, not proof of agent death;
        attention=waiting_on_agent only when a question or the next-experiment decision
        is pending and the agent has been quiet.
        """
        from looplab.harness.progress import snapshot
        if _RUN_GENERATION_RE.fullmatch(expected_generation) is None:
            raise HTTPException(400, "expected_generation must be a SHA-256 token")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "X-LoopLab-Token, Authorization"
        rd = _run_dir(run_id)
        result = snapshot(rd, expected_generation,
                          activity_reader=public_node_activity, offset=offset, limit=limit,
                          language=language, root=srv.root)
        if request_agent_token(request):
            srv.agent_activity.observe(rd, result["generation"])
        from looplab.serve.agent_activity import waiting_for_agent
        from looplab.serve.agent_events import notify_health_for_run
        result["agent_activity"] = srv.agent_activity.snapshot(
            rd, result["generation"], waiting=waiting_for_agent(result))
        result["agent_notify"] = notify_health_for_run(srv.root, run_id)
        if brief:
            from looplab.harness.progress_summary import brief as compact_progress
            return compact_progress(result)
        return result

    @router.get("/api/runs/{run_id}/result-notices")
    def get_result_notices(run_id: str, response: Response,
                           expected_generation: str = Query(..., pattern=r"^[0-9a-fA-F]{64}$"),
                           limit: int = Query(50, ge=1, le=200),
                           cursor: Optional[str] = Query(None, max_length=256)):
        """Brief node/run completion evidence for Assistant chat. Pure read, no model call.

        Current attempts only; incomplete event sources fail closed. Run completion
        waits for finalization and engine release. Commentary is separate agent prose.
        Follow next_cursor for older current receipts; changed anchor evidence
        requires refreshing the latest page. Reads never submit or resume work.
        """
        from looplab.serve.result_notices import snapshot
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "X-LoopLab-Token, Authorization"
        return snapshot(srv, _run_dir(run_id), expected_generation, limit=limit, cursor=cursor)

    @router.post("/api/runs/{run_id}/result-notices")
    def publish_result_commentary(run_id: str, body: ResultCommentaryBody):
        """Attach a short external interpretation to an exact measured completion.

        First GET its receipt_id/evidence_token. Retry a lost response with the
        same action_id and body. One comment per receipt version; changed evidence
        withdraws old commentary. Does not append owner chat or execute actions.
        """
        from looplab.serve.result_notices import publish
        return with_readability(publish(srv, _run_dir(run_id), body), body)

    @router.get("/api/runs/{run_id}/harness-checkpoints")
    def get_harness_checkpoints(run_id: str, request: Request, response: Response,
                                expected_generation: str = Query(...)):
        """Pending mandatory stage checks and live training/rank observations."""
        from looplab.harness.checkpoints import pending
        if _RUN_GENERATION_RE.fullmatch(expected_generation) is None:
            raise HTTPException(400, "expected_generation must be a SHA-256 token")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "X-LoopLab-Token, Authorization"
        rd = _run_dir(run_id)
        try:
            result = {"pending": pending(rd, expected_generation)}
        except OSError as exc:
            raise HTTPException(503, "checkpoint ledger unavailable") from exc
        # The controller can spend an hour monitoring training without needing a new proposal.
        # Count that authenticated workflow read after validation, never browser/owner polling.
        if request_agent_token(request):
            srv.agent_activity.observe(rd, expected_generation, read_kind="harness-checkpoints")
        return result

    @router.post("/api/runs/{run_id}/harness-checkpoints")
    def answer_harness_checkpoint(run_id: str, body: ExternalCheckpointAnswer, request: Request):
        """Answer exactly one checkpoint; the engine applies the verdict before advancing.

        The stored answer names its author: `agent` for the harness credential, `human` for the
        owner. Questions the run's declared monitor rules cover are answered by LoopLab itself
        (`answerer: rule`) and never reach this route."""
        from looplab.harness.checkpoints import respond
        # `human` only when an owner token is configured and THIS request used it; on an open
        # (token-less) UI the two parties are indistinguishable and the historical reading — the
        # external agent answers checkpoints — stands.
        owner = bool(getattr(srv, "owner_auth_enabled", False)) and not request_agent_token(request)
        rd = _run_dir(run_id)
        result = with_readability(respond(srv, rd, body, answerer="human" if owner else "agent"), body)
        if request_agent_token(request):
            srv.agent_activity.observe_authored(rd, body.expected_generation.lower(),
                                                "checkpoint_answer")
        return result

    @router.get("/api/runs/{run_id}/harness-monitor-rules")
    def get_harness_monitor_rules(run_id: str, response: Response):
        """The run's declared routine-answer rules for checkpoints (null when none)."""
        from looplab.harness.monitor_rules import read_rules
        response.headers["Cache-Control"] = "no-store"
        return {"rules": read_rules(_run_dir(run_id))}

    @router.put("/api/runs/{run_id}/harness-monitor-rules")
    def put_harness_monitor_rules(run_id: str, body: dict, request: Request):
        """Declare which checkpoint questions are ROUTINE, so LoopLab answers them itself.

        Body: `{"train_monitor": {"routine_if": {"loss_finite": true, "progress_advances": true,
        "forbid_patterns": ["Traceback", "out of memory"]}}, "stage_check": {"routine_if":
        {"require_patterns": ["Saved checkpoint"]}}}`. A rule only ever answers continue/proceed
        (`answerer: rule`); anything it does not cover stays open for the agent. `{}` clears."""
        from looplab.harness.monitor_rules import RulesRefused, rules_path, write_rules
        rd = _run_dir(run_id)
        if not {k: v for k, v in body.items() if k != "version"}:
            rules_path(rd).unlink(missing_ok=True)
            return {"rules": None}
        try:
            owner = (bool(getattr(srv, "owner_auth_enabled", False))
                     and not request_agent_token(request))
            return {"rules": write_rules(rd, body, author="human" if owner else "agent")}
        except RulesRefused as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/api/runs/{run_id}/harness-hypotheses")
    def get_harness_hypotheses(run_id: str, expected_generation: str = Query(...)):
        """Live pure-belief board and whether configured duplicate review is due."""
        from looplab.harness.hypotheses import board_status
        if _RUN_GENERATION_RE.fullmatch(expected_generation) is None:
            raise HTTPException(400, "expected_generation must be a SHA-256 token")
        return board_status(_run_dir(run_id), expected_generation)

    @router.post("/api/runs/{run_id}/harness-hypotheses")
    def review_harness_hypotheses(run_id: str, body: ExternalHypothesisReview):
        """Record a duplicate review; a merge and its receipt append atomically."""
        from looplab.harness.hypotheses import review_board
        return with_readability(review_board(srv, _run_dir(run_id), body), body)

    @router.get("/api/runs/{run_id}/harness-selection")
    def get_harness_selection(run_id: str, expected_generation: str = Query(...)):
        """Current selector ties and MCTS branches requiring an agent judgment."""
        from looplab.harness.selection import status
        if _RUN_GENERATION_RE.fullmatch(expected_generation) is None:
            raise HTTPException(400, "expected_generation must be a SHA-256 token")
        return status(_run_dir(run_id), expected_generation)

    @router.post("/api/runs/{run_id}/harness-selection/verify")
    def verify_harness_selection(run_id: str, body: ExternalVerifierBody):
        """Score one complete live selector tie against its evidence digests."""
        from looplab.harness.selection import verify_group
        return verify_group(srv, _run_dir(run_id), body)

    @router.post("/api/runs/{run_id}/harness-selection/values")
    def estimate_harness_values(run_id: str, body: ExternalValueBody):
        """Estimate remaining headroom for the complete live MCTS candidate batch."""
        from looplab.harness.selection import estimate_values
        return estimate_values(srv, _run_dir(run_id), body)

    @router.post("/api/runs/{run_id}/operator-notes")
    def publish_operator_note_route(run_id: str, body: OperatorNoteBody, request: Request):
        """Record durable operator guidance, never agent-authored operator authority."""
        from looplab.serve.principal import require_owner
        from looplab.harness.operator_notes import publish_operator_note
        require_owner(request, "publish operator notes")
        return publish_operator_note(srv, _run_dir(run_id), body)

    @router.post("/api/runs/{run_id}/lessons")
    def publish_external_lesson(run_id: str, body: ExternalLessonBody):
        """Record an external agent's evidence-linked cross-run lesson idempotently.

        Read the run state for expected_generation and terminal node IDs, then submit
        a generalizable conclusion. The server stamps task scope, run identity and
        node lifecycle signatures; retry a lost response with the same action_id.
        """
        from looplab.harness.lessons import publish_lesson
        return with_readability(publish_lesson(srv, _run_dir(run_id), body), body)

    @router.post("/api/runs/{run_id}/skill-candidates")
    def publish_external_skill(run_id: str, body: ExternalSkillBody):
        """Draft an auto-skill from a fresh supported lesson; promotion is server-derived."""
        from looplab.harness.skills import publish_skill_candidate
        return with_readability(publish_skill_candidate(srv, _run_dir(run_id), body), body)

    @router.post("/api/runs/{run_id}/harness-decisions")
    def record_harness_decision(run_id: str, body: ExternalDecisionBody, request: Request):
        """Record a reviewed choice for an enabled phase, bound to the submitted idea."""
        from looplab.harness.decisions import publish_decision
        rd = _run_dir(run_id)
        result = with_readability(publish_decision(srv, rd, body), body)
        _authored(request, rd, getattr(body, "expected_generation", None), "decision")
        return result

    @router.post("/api/runs/{run_id}/harness-reviews")
    def record_harness_review(run_id: str, body: ExternalReviewBody, request: Request):
        """Record a configured end-of-run review, including a reason for no action."""
        from looplab.harness.reviews import publish_review
        rd = _run_dir(run_id)
        result = with_readability(publish_review(srv, rd, body), body)
        _authored(request, rd, getattr(body, "expected_generation", None), "review")
        return result

    def _authored(request, rd, generation, kind):
        if request_agent_token(request) and isinstance(generation, str):
            srv.agent_activity.observe_authored(rd, generation.lower(), kind)

    @router.post("/api/runs/{run_id}/novelty-preview")
    def novelty_preview(run_id: str, body: NoveltyPreviewBody):
        """Compare an idea with tried nodes using LoopLab's pure graded novelty rubric.

        This is advisory: concept tags may be agent-authored, and the agent decides whether
        to submit, revise or abandon a candidate. It does not call an internal model.
        """
        from looplab.core.models import Idea
        from looplab.search.concept_tagging import graph_from_node_concepts
        from looplab.search.graded_novelty import grade_novelty

        rd = _run_dir(run_id)
        events = EventStore(rd / "events.jsonl").read_all()
        generation = run_generation_token(events)
        if not generation or generation != body.expected_generation.lower():
            raise generation_conflict("The run changed before novelty was inspected.",
                                      expected=body.expected_generation, current=generation or None,
                                      remediation="Reload run state and inspect the new generation.")
        try:
            idea = Idea.model_validate(body.idea)
        except Exception as exc:
            raise HTTPException(400, "invalid candidate idea") from exc
        state = fold(events)
        graph, tags = graph_from_node_concepts(state.node_concepts)
        for cid in idea.concepts:
            graph.ensure(cid)
        grade = grade_novelty(state, idea, graph, tags=tags,
                              idea_tags=frozenset(idea.concepts))
        return {"generation": generation, "advisory": True,
                "concept_source": "authored tags (not independent classifier evidence)",
                "grade": grade.__dict__}

    @router.get("/api/runs/{run_id}/lifecycle")
    def get_lifecycle(run_id: str):
        """Bounded identity/liveness probe used after a terminal SSE stream closes."""
        return srv.state_probe(_run_dir(run_id))

    @router.get("/api/runs/{run_id}/concepts")
    def get_concepts(run_id: str, response: Response, lens: str = "is_a",
                     rels: Optional[str] = None, seq: Optional[int] = None):
        """Return one versioned, bounded, generation-bound ConceptFrame."""
        from looplab.search.concept_lens import default_lenses

        rd = _run_dir(run_id)
        lens_pack = default_lenses()
        canonical_lens, requested_spec, lens_registration = _concept_lens_request(
            lens, rels, lens_pack)
        if seq is not None and seq < -1:
            raise HTTPException(400, {
                "code": "concept_seq_invalid",
                "message": "Historical concept sequence must be -1 or greater.",
            })

        # the exact event-prefix fold and every lens-independent bounded read model are
        # cached together; switching lenses now performs only this pure tree projection.
        core = _materialize_concept_core(rd, run_id, seq, lens_pack)
        frame = _project_concept_frame(
            core, requested_lens=canonical_lens, lens_pack=lens_pack,
            requested_spec=requested_spec, lens_registration=lens_registration)
        response.headers["Cache-Control"] = "no-store"
        return frame

    @router.post("/api/runs/{run_id}/concepts/lens")
    async def derive_concept_lens(run_id: str, request: Request, response: Response):
        """Create one generation-bound derived lens behind a durable paid-work claim."""
        return await durable_derive_concept_lens(
            srv, run_id, request, response, materialize_core=_materialize_concept_core)

    @router.get("/api/runs/{run_id}/concepts/lens/recovery")
    def recover_concept_lens_receipt(run_id: str, response: Response,
                                     expected_generation: str = Query(...)):
        """Discover current-generation paid work after the browser loses its private receipt.

        This owner-plane projection intentionally contains no prompt, digest, paid idempotency key,
        or resolution key. It is observational only: an orphan remains fenced until the operator
        submits the separately idempotent recovery-abandon command below.
        """
        return durable_recover_concept_lens_receipt(
            srv, run_id, response, expected_generation,
            materialize_core=_materialize_concept_core)

    @router.post("/api/runs/{run_id}/concepts/lens/recovery/abandon")
    async def abandon_recovered_concept_lens(run_id: str, request: Request,
                                             response: Response):
        """Resolve one exactly identified orphan without possessing or replaying its paid key."""
        return await durable_abandon_recovered_concept_lens(
            srv, run_id, request, response, materialize_core=_materialize_concept_core)

    @router.post("/api/runs/{run_id}/concepts/lens/abandon")
    async def abandon_concept_lens(run_id: str, request: Request, response: Response):
        """Explicitly terminalize an orphaned/uncertain paid claim without provider retry.

        This is deliberately operator-driven and never time-based.  A process-local running worker
        blocks abandonment, but a worker in an older process may still finish concurrently; the
        shared command sequencer makes its late terminal lose cleanly to whichever terminal commits
        first.  Provider-side completion, billing, and usage can remain unknowable after abandonment.
        """
        return await durable_abandon_concept_lens(
            srv, run_id, request, response, materialize_core=_materialize_concept_core)

    def _assert_historical_generation(rd: Path, expected: Optional[str]) -> str:
        """One half of the historical-detail CAS: the generation, or a 409 saying it moved.

        NO COMMAND SEQUENCER (2026-09-03). This took `srv.commands.sequence(rd)` — the EXCLUSIVE
        cross-process per-run lock, which fails CLOSED with a 503 on its acquire timeout — to serve a
        GET, so historical node detail was refused whenever a writer held the run, i.e. most of the
        time on a live one.

        The lock was never what made this correct. A read fence is made correct by a CAS ACROSS the
        read, and `node_detail` already calls this before AND after its fold — the comment there says
        so in as many words ("the expensive fold runs without the exclusive command sequencer") — so
        the first call holding the lock proved nothing the second call did not. Holding it across the
        fold would be a different and much worse design: the fold is the expensive part.

        `commands.generation_fence` is the shared read-side primitive, so this and the trace family's
        `_begin_trace_read`/`_finish_trace_read` cannot drift on what a read fence is.
        """
        if expected is None:
            raise HTTPException(400, {
                "code": "historical_generation_required",
                "message": "Historical node detail requires the exact run generation.",
                "remediation": "Use the generation returned by the historical /state response.",
            })
        _rd, current = srv.commands.generation_fence(rd)
        if expected != current:
            raise generation_conflict(
                "The run was reset or replaced before historical detail was read.",
                expected=expected, current=current or None,
                remediation="Open the current generation or reload the exact historical view.")
        return current

    @router.get("/api/runs/{run_id}/events")
    async def stream_events(run_id: str, request: Request):
        """Stream canonical public state frames — a full `state` frame first, then `state_delta`
        frames against the frame this connection last sent — including the Cards completeness
        receipt."""
        def _open_stream_run():
            rd = _run_dir(run_id)
            try:
                return rd, same_file_kind(rd.lstat())
            except OSError as exc:
                raise HTTPException(404, "no such run") from exc

        # OFF the loop, like every later step of this stream (review 2026-09-22, SRV2-06): resolving
        # the run reads the deletion fence and lstats the log, and an `async def` handler that does
        # filesystem work inline stalls every other request in the process for its duration.
        rd, initial_identity = await anyio.to_thread.run_sync(_open_stream_run)

        def _same_stream_run() -> bool:
            """Revalidate the exact directory captured before this streaming response started."""
            try:
                current = _run_dir(run_id)
                entry = current.lstat()
            except (HTTPException, OSError):
                # End the already-started response cleanly. The fetch-stream client reconnects and
                # receives the authoritative 404/410 (or a temporary availability response) from
                # the route boundary instead of accepting a fabricated empty state after quarantine.
                return False
            current_identity = same_file_kind(entry)
            return current == rd and current_identity == initial_identity

        async def gen():
            last_sent = -2
            last_alive = None
            last_lane_hour = None
            last_generation = None
            last_event_count = None
            last_beat = time.monotonic()
            # The payload this CONNECTION last sent, as its own parsed copy (never the cache's
            # object), so the next frame can be a delta against it (doc 52 row 29).
            last_payload = None
            # A quiet/"thinking" run (a long LLM call or eval) advances no seq and flips no liveness,
            # so without this the stream goes byte-silent. Behind jupyter-server-proxy (tornado) and
            # any nginx hop, an idle read-timeout then tears the connection down → the client reconnects
            # → full re-fold → drops again: a reconnect sawtooth that freezes the live UI. Emit an SSE
            # comment every KEEPALIVE seconds of silence so the proxy's idle timer never fires; a failed
            # keepalive write also surfaces a proxy-side disconnect promptly (X-Accel-Buffering is an
            # nginx-only hint that tornado ignores, so the regular small write is what actually flows).
            KEEPALIVE = 15.0
            # engine_running is a post-fold liveness probe with no seq of its own: a run that dies
            # AFTER its last event (a zombie) never advances seq, so also re-emit when liveness flips,
            # else the stalled/zombie UI never updates over a live stream. The live upstream lane's
            # "advances in the last hour" is the other serve-time stamp with no seq of its own
            # (`upstream_serve.py::live_view_at`): an advance AGING OUT of the hour changes the
            # payload with nothing appended, so a change of it re-emits too.
            # Initial snapshot so a fresh/reconnecting client is immediately correct.
            while True:
                if await request.is_disconnected():
                    break
                payload = await anyio.to_thread.run_sync(_state_payload, rd)
                # Deletion atomically renames the directory out of the run namespace. Revalidate
                # after building the snapshot so that race cannot emit one ghost empty frame; a
                # later replacement at the same textual path is rejected by directory identity too.
                if not await anyio.to_thread.run_sync(_same_stream_run):
                    break
                alive = payload["state"].get("engine_running")
                lane = payload["state"].get("upstream_live")
                lane_hour = lane.get("advances_last_hour") if isinstance(lane, dict) else None
                generation = payload.get(RUN_GENERATION_FIELD)
                event_count = payload.get("event_count")
                if (payload["seq"] != last_sent or alive != last_alive
                        or lane_hour != last_lane_hour
                        or generation != last_generation or event_count != last_event_count):
                    same_generation = generation == last_generation
                    last_sent = payload["seq"]
                    last_alive = alive
                    last_lane_hour = lane_hour
                    last_generation = generation
                    last_event_count = event_count
                    last_beat = time.monotonic()
                    # THE DELTA FRAME (doc 52 row 29) — see `_encode_state_frame`, which builds it
                    # OFF the event loop (review 2026-09-22, SRV2-06). A fresh connection — one
                    # presenting `Last-Event-ID` included — always starts with a full frame.
                    kind, body, last_payload = await anyio.to_thread.run_sync(
                        _encode_state_frame, payload, last_payload, same_generation, generation,
                        event_count)
                    yield (f"id: {payload['seq']}\n"
                           f"event: {kind}\n"
                           f"data: {body}\n\n")
                    if (payload["state"].get("finished") and alive is False
                            and payload["state"].get("phase") != PHASE_FINALIZING):
                        # ``run_finished`` precedes the engine releasing its singleton while terminal
                        # reports/cost/lessons are still being flushed; an error finish with the stop
                        # intent preserved is also canonical finalization recovery, not terminal. Keep
                        # the stream open through
                        # that FINISHING window; emitting ``done`` on the event alone made the browser
                        # close/reconnect every 2.5s while the canonical lifecycle correctly remained
                        # non-terminal. Once the driver is gone, end this stream — the client then
                        # reconnect-polls so a later reopen is picked up without a manual reload.
                        yield f"event: {SSE_DONE}\ndata: {{}}\n\n"
                        break
                elif time.monotonic() - last_beat >= KEEPALIVE:
                    last_beat = time.monotonic()
                    yield ": keepalive\n\n"     # ignored by EventSource; resets the proxy read-timer
                await anyio.sleep(POLL_SECONDS)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------------ node detail
    def _node_attempt(st, nid: int) -> Optional[int]:
        """Current lifecycle for a folded node or its pre-create building marker.

        Kept as a local seam over the shared `core.node_evidence.node_attempt`, which the reviewer
        route reads too — both metric-sidecar readers must fence on the SAME attempt."""
        return node_attempt(st, nid)

    def _cached_node_attempt(rd: Path, nid: int) -> Optional[int]:
        """Current attempt, from the run's `AppState.trace_facts` (review 2026-09-22, SRV2-05).

        Trace/log polls need a before+after lifecycle CAS, but four fresh full event folds every four
        seconds defeats the point of the indexed trace path. The facts are keyed by the exact
        events-file identity, so an unchanged log is a stat+lookup while an append/reset still changes
        the observation used by the second check.

        THROUGH `core.node_evidence`, not a second derivation. Five routes fence a reset on this
        answer; when it was spelled twice — once typed over `RunState`, once by dict spelunking here —
        a renamed field or a changed marker shape moved only one of them, and two routes would then
        disagree about the same reset. `TraceFacts` precomputes the typed `node_attempt` for every id
        it can answer for.

        THE COST THIS USED TO NAME IS GONE: it read the attempt off `_state_payload`, and on a LIVE
        run every append changes the events-file identity, so each node_logs/node_trace/conversation
        request paid up to two full fold + model_dump + public-card-projection rebuilds (before/after
        CAS) to read one integer — 650-760 ms per poll measured on an 11 MB run. A facts miss is now
        one fold and an extraction, with no public projection and no `RunState` kept.
        """
        return srv.trace_facts(rd).attempt(nid)

    # The node-lifecycle compare-and-swap every per-node evidence route runs, spelled ONCE.
    #
    # `node_attempt_changed` is raised from a dozen places here and each carried its own hand-copied
    # four-key body — so the wire contract of a refusal the UI branches on (`useTraceRetry`,
    # `traceScrollModel.js`'s superseded-vs-unreadable vocabulary) lived in a dozen literals that
    # nothing held together, and the newest route was written by copying the previous one verbatim.
    # The MESSAGE is a required argument because it is the half that legitimately differs: it names
    # the evidence being read ("its trace", "its episodes") and the operator reads it.
    def _attempt_cas_409(nid: int, expected: Optional[int], current: Optional[int], message: str, *,
                         remediation: str = "Reload node state and request the current attempt.",
                         **extra) -> HTTPException:
        return HTTPException(409, {
            "code": "node_attempt_changed",
            "node_id": nid,
            **extra,
            "expected_attempt": expected,
            "current_attempt": current,
            "message": message,
            "remediation": remediation,
        })

    def _assert_attempt_unchanged(rd: Path, nid: int, current_attempt: int, *, message: str) -> int:
        """Re-read the node's lifecycle AFTER a trace read and refuse if it moved.

        Returns the (unchanged) attempt so a caller can use it without a third read. The `is not
        None else 0` settle is part of the rule and not incidental: a setup/pseudo-node and a legacy
        trace row have no folded lifecycle marker, so they are attempt zero on BOTH sides of the CAS
        — and a helper that skipped it would compare `None` against `0` and refuse every such read.
        """
        observed = _cached_node_attempt(rd, nid)
        after_attempt = observed if observed is not None else 0
        if after_attempt != current_attempt:
            raise _attempt_cas_409(nid, current_attempt, after_attempt, message)
        return after_attempt

    def _legacy_node_log_dir_identity(rd: Path, nid: int) -> Optional[tuple[int, int]]:
        """Prove a legacy attempt-zero log directory is this run's exact node child.

        Old runs can have durable ``nodes/node_N`` logs without a folded ``node_created`` or
        ``node_building`` lifecycle row.  That compatibility case must not turn an arbitrary path
        occupying the legacy spelling into node evidence: require a correlated folded run identity,
        real (non-reparse) ``nodes`` and ``node_N`` directories, their canonical direct-child paths,
        and a stable inode observation.  ``node_logs`` compares this receipt again after reading, in
        addition to its run-generation/reset fences.
        """
        if type(nid) is not int or nid < 0:
            return None
        try:
            # The folded run identity, from the trace family's narrow read (review 2026-09-22,
            # SRV2-05) rather than a whole public-state build for one string.
            if srv.trace_facts(rd).run_id != rd.name:
                return None

            run = rd.resolve(strict=True)
            nodes = run / "nodes"
            node_dir = nodes / f"node_{nid}"
            reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))

            nodes_info = nodes.lstat()
            before = node_dir.lstat()
            if (not stat.S_ISDIR(nodes_info.st_mode)
                    or not stat.S_ISDIR(before.st_mode)
                    or int(getattr(nodes_info, "st_file_attributes", 0) or 0) & reparse_flag
                    or int(getattr(before, "st_file_attributes", 0) or 0) & reparse_flag
                    or nodes.resolve(strict=True) != nodes
                    or node_dir.resolve(strict=True) != node_dir):
                return None
            after = node_dir.lstat()
        except (OSError, RuntimeError, ValueError):
            return None

        # Type and reparse policy are validated immediately above on every call. The receipt itself
        # answers the canonical weaker question: did this child pathname keep pointing at the same
        # filesystem entry while logs were read?
        identity = same_file_entry(before)
        # `st_ino` by NAME, not `identity[1]`: a positional read of a stat identity is only as right
        # as the reader's memory of a layout it does not own (review 2026-09-22, SRV2-07).
        if not before.st_ino or same_file_entry(after) != identity:
            return None
        return identity

    def _node_trace_snapshot(rd: Path, nid: int, *, attempt: int) -> tuple[dict, Optional[str]]:
        """Project one node trace only when its cheap file CAS is stable across the read."""
        before = trace_file_revision(rd / "spans.jsonl")
        trace = _node_trace(rd, nid, attempt=attempt)
        after = trace_file_revision(rd / "spans.jsonl")
        return trace, before if before is not None and before == after else None

    @router.get("/api/runs/{run_id}/nodes/{nid}")
    def node_detail(run_id: str, nid: int, seq: Optional[int] = None,
                    expected_generation: Optional[str] = None):
        rd = _run_dir(run_id)
        # Historical Inspector/Report must use the same prefix fold as the visible DAG.  Falling back
        # to the live fold here leaked later code, annotations and confirmations into old snapshots.
        request_generation = (_assert_historical_generation(rd, expected_generation)
                              if seq is not None or expected_generation is not None else None)
        historical_generation = request_generation if seq is not None else None
        # A historical prefix is read ONCE and kept: the withheld-lifecycle scan below reads the
        # same rows rather than parsing the whole log a second time.
        prefix_events = srv.events(rd, seq) if seq is not None else None
        st = fold(prefix_events) if prefix_events is not None else srv.state(rd)
        if request_generation is not None:
            # The expensive fold runs without the exclusive command sequencer. A reset may win while
            # it is assembled, but a mixed-generation payload is rejected before any field is returned.
            request_generation = _assert_historical_generation(rd, expected_generation)
            if seq is not None:
                historical_generation = request_generation
        n = st.nodes.get(nid)
        if n is None:
            # A node still BUILDING has no node_created yet (not in st.nodes), but its create_node
            # sub-spans (propose/implement generations + tool calls) already flush to spans.jsonl tagged
            # with this node_id AS THEY COMPLETE. Serve a minimal in-progress detail carrying that live
            # trace instead of 404ing — otherwise the Trace tab can't fill in until the whole build ends
            # (the exact "nothing, then everything at once" the operator hit).
            if seq is not None:
                raise HTTPException(404, "no such node at requested sequence")
            # Prefer THIS node's own build marker from the multi-build collection; under parallel_build>1
            # the singular `st.building` holds only the last-appended build, so keying off it would return
            # a sibling build's operator/parent_ids. Fall back to the singular for a serial-build log.
            b = st.buildings.get(nid)
            if b is None and st.building and st.building.get("node_id") == nid:
                b = st.building
            attempt = _node_attempt(st, nid)
            trace, trace_revision = _node_trace_snapshot(rd, nid, attempt=attempt or 0)
            building = bool(b)
            if building or trace.get("nodes"):
                b = b or {}
                if request_generation is not None:
                    request_generation = _assert_historical_generation(rd, expected_generation)
                return {"id": nid, "status": "building",
                        "parent_comparison": None,
                        "activity": public_node_activity(st, nid),
                        "attempt": attempt or 0, "run_generation": request_generation,
                        "operator": b.get("operator"), "parent_ids": b.get("parent_ids", []),
                        "idea": None, "code": "", "annotations": [], "trace": trace,
                        "trace_revision": trace_revision}
            raise HTTPException(404, "no such node")
        out = n.model_dump(mode="json")
        out.update(public_node_times(n))
        # A lifecycle a pause WITHHELD reads `queued`, not `evaluating` (doc 69 69.12b) — its row is
        # diagnostic, so the log is read for it, and only for the one state it can change: a pending
        # lifecycle the current owner admitted. Off the prefix already read on a historical view;
        # through the run's REUSED store on the live one, which parses only the bytes appended
        # since its previous read — `srv.events` re-parsed the whole log on every 4 s Inspector
        # poll of an evaluating node (critic 2026-09-30: 654 -> 1207 ms on a 30,900-event log).
        # The store may have read a row or two past the fold above; the next poll settles that.
        withheld = frozenset()
        if n.status is NodeStatus.pending and n.eval_activity_started is True:
            withheld = withheld_lifecycles(prefix_events if prefix_events is not None
                                           else srv.event_store(rd).read_all())
        out["activity"] = public_node_activity(st, nid, withheld=withheld)
        out["parent_comparison"] = public_parent_comparison(n)
        out["parent_edit"] = public_parent_edit(n, st)
        out["annotations"] = st.annotations.get(nid, [])
        out["confirm_seeds_detail"] = st.confirm_seed_results.get(nid, {})
        # parent diff (vs the first parent's solution.py) — files-as-truth lineage
        if n.parent_ids:
            p = st.nodes.get(n.parent_ids[0])
            if p is not None:
                out["parent_code"] = p.code
                out["parent_id_diffed"] = p.id
        # spans.jsonl is a current sidecar rather than an event-versioned projection. Never label its
        # future contents as historical; the UI explains that trace is unavailable in History.
        # Deliberately NO `?span_limit=` here, even though this payload is what the Inspector's Trace
        # tab first renders. Three reasons, and the third is the one that bites: (1) this route folds
        # the whole event log and assembles code/annotations/parent-diff, so paging a trace through it
        # re-pays all of that per click, while `/nodes/{nid}/trace` is O(node) via the span index and
        # already takes a `limit`; (2) the historical branch below returns NO trace at all, so the
        # parameter would be dead exactly where the generation assertion is load-bearing; (3) a limit
        # that DID apply here would have to be re-fenced against `_assert_historical_generation`,
        # since the window is chosen after the first assertion and the payload is returned after the
        # last — a second paging path is a second chance to publish a mixed-generation payload for a
        # window the operator could already get from the endpoint built for it.
        if seq is None:
            out["trace"], out["trace_revision"] = _node_trace_snapshot(
                rd, nid, attempt=n.attempt)
        else:
            out["trace"], out["trace_revision"] = {"nodes": []}, None
        if request_generation is not None:
            request_generation = _assert_historical_generation(rd, expected_generation)
        out["run_generation"] = request_generation
        if seq is not None:
            out["historical_seq"] = seq
            out["historical_generation"] = historical_generation
        return out

    def _node_dir(rd: Path, nid: int) -> Optional[Path]:
        """The node's workdir, or None when it is absent or not a REAL directory of this run.

        The workdir is the candidate's cwd, and a linked `nodes/node_N` is as reachable to it as a
        linked log (review 2026-09-22, SRV2-03) — `core/node_evidence.py::node_workdir` refuses it,
        and every file under it is then read through `read_bounded_regular_file`."""
        return node_workdir(rd, nid)

    @router.get("/api/runs/{run_id}/nodes/{nid}/seed-files")
    def node_seed_files(run_id: str, nid: int, expected_generation: str,
                        attempt: int = Query(..., ge=0), offset: int = Query(0, ge=0),
                        limit: int = Query(100, ge=1, le=200),
                        path: Optional[str] = Query(None, max_length=4096)):
        """Verified pre-overlay base inventory/text, explicitly read for one current measured attempt."""
        from looplab.core.errors import UpstreamRefusal
        from looplab.engine.upstream_state import events_for
        from looplab.serve.seed_files import SeedFilesUnavailable, seed_files
        rd = _run_dir(run_id)
        generation = _assert_historical_generation(rd, expected_generation)
        try:
            events = events_for(rd)
        except UpstreamRefusal as exc:
            raise HTTPException(409, {"code": "seed_archive_unavailable",
                "message": "events.jsonl is incomplete, unreadable or exceeds the 32 MiB verified-read limit."}) from exc
        node = fold(events).nodes.get(nid)
        if node is None:
            raise HTTPException(404, "no such node")
        if node.attempt != attempt:
            raise _attempt_cas_409(nid, attempt, node.attempt,
                                   "The node was reset before its recorded base was read.")
        try:
            result = seed_files(rd, node, events, offset=offset, limit=limit, path=path)
        except SeedFilesUnavailable as exc:
            raise HTTPException(409, {"code": "seed_archive_unavailable", "message": str(exc),
                                     "remediation": "Inspect the recorded archive and attempt; no live-source fallback is used."}) from exc
        _assert_historical_generation(rd, expected_generation)
        try:
            current = fold(events_for(rd)).nodes.get(nid)
        except UpstreamRefusal as exc:
            raise HTTPException(409, {"code": "seed_archive_unavailable",
                "message": "events.jsonl became unavailable while the recorded base was read."}) from exc
        if current is None or current.attempt != attempt or current.tombstoned:
            raise _attempt_cas_409(nid, attempt, current.attempt if current else None,
                                   "The node changed while its recorded base was read.")
        if (current.status != node.status or (current.metric_provenance or {}).get("base_revision")
                != (node.metric_provenance or {}).get("base_revision")):
            raise HTTPException(409, {"code": "seed_archive_unavailable",
                "message": "The recorded base evidence changed while it was read."})
        _assert_historical_generation(rd, expected_generation)
        result["run_generation"] = generation
        return result

    def _task_edit_surface(rd: Path) -> list:
        """The task snapshot's `edit_surface`, normalized like the engine reads it; [] when absent
        or unreadable (a missing surface only removes WORKSPACE rows, never authored ones)."""
        try:
            snap = json.loads((rd / "task.snapshot.json").read_text(encoding="utf-8"))
            from looplab.adapters.tasks import normalize_task
            surface = (normalize_task(snap) if isinstance(snap, dict) else {}).get("edit_surface")
        except (OSError, ValueError, TypeError, AttributeError, HTTPException):
            # Best-effort context for a read-only table: an unreadable/odd snapshot only removes
            # WORKSPACE rows, never authored ones.
            return []
        return [s for s in surface if isinstance(s, str)] if isinstance(surface, list) else []

    def _attempt_eval_command_and_effective_config(rd: Path, nid: int, attempt: int) -> tuple[Optional[list], Optional[dict]]:
        """Resolve the eval command active at `(nid, attempt)` without misattributing a later
        `task_changed` snapshot to an earlier attempt, plus any recorded `effective_config` row."""
        eff_cfg = None
        node_seq = -1
        later_task_changed = False
        try:
            events = srv.events(rd)
        except (OSError, ValueError, HTTPException):
            events = []
        for ev in events:
            d = ev.data if isinstance(ev.data, dict) else {}
            if d.get("node_id") == nid:
                ev_gen = d.get("generation", d.get("attempt", 0))
                if ev_gen == attempt or (ev.type == "node_created" and attempt == 0):
                    node_seq = max(node_seq, ev.seq)
            if ev.type == "effective_config" and d.get("node_id") == nid and d.get("generation", 0) == attempt:
                eff_cfg = {k: d.get(k) for k in ("effective", "by_stage", "mismatches", "conflicts",
                                                 "unknown", "checked", "declared", "sources_read")}
        if node_seq >= 0:
            later_task_changed = any(ev.type == "task_changed" and ev.seq > node_seq for ev in events)
        if later_task_changed:
            # Reconstruct the amendment command active at `node_seq` from `protocol_amendments.jsonl`
            # (`changes.eval_command.{expected,command}`) when recorded; never attribute a newer
            # `task.snapshot.json` command to an earlier node.
            try:
                from looplab.harness.campaign import read_journal
                rows, health = read_journal(rd)
                if health.get("read_complete"):
                    cmd = None
                    first_future_expected = None
                    for row in rows:
                        if row.get("kind") != "task":
                            continue
                        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
                        ec = ((payload.get("changes") or {}).get("eval_command")
                              if isinstance(payload.get("changes"), dict) else None)
                        if not isinstance(ec, dict):
                            ec = payload.get("eval_command") if isinstance(payload.get("eval_command"), dict) else {}
                        after_cmd = ec.get("command") if isinstance(ec.get("command"), list) else ec.get("after")
                        before_cmd = ec.get("expected") if isinstance(ec.get("expected"), list) else ec.get("before")
                        at_seq = int(row.get("at_event_seq", -1))
                        if at_seq <= node_seq:
                            if isinstance(after_cmd, list):
                                cmd = after_cmd
                        elif first_future_expected is None and isinstance(before_cmd, list):
                            first_future_expected = before_cmd
                    return (cmd if cmd is not None else first_future_expected), eff_cfg
            except (OSError, ValueError, TypeError, HTTPException):
                pass
            return None, eff_cfg
        try:
            snap = json.loads((rd / "task.snapshot.json").read_text(encoding="utf-8"))
            cmd = ((snap.get("eval") if isinstance(snap, dict) else None) or {}).get("command")
            return (cmd if isinstance(cmd, list) else None), eff_cfg
        except (OSError, ValueError, TypeError):
            return None, eff_cfg

    @router.get("/api/runs/{run_id}/nodes/{nid}/runtime-params")
    def node_runtime_params(run_id: str, nid: int, expected_generation: str,
                            attempt: int = Query(..., ge=0)):
        """The configuration documents one attempt carried, as a flat parameter table (doc 77 §2).

        Authored carriers come from the node's folded `files`; the task's literal `edit_surface`
        configuration files come from the attempt's workdir. Secret-named files are withheld and
        credential-shaped values masked (`serve/runtime_params.py`). Fenced like `seed-files`: the run
        generation and the node attempt are compared before and after the read, so a reset between
        them is a 409, never a table from another attempt."""
        from looplab.serve.runtime_params import runtime_params
        rd = _run_dir(run_id)
        generation = _assert_historical_generation(rd, expected_generation)
        node = srv.state(rd).nodes.get(nid)
        if node is None or node.tombstoned:
            raise HTTPException(404, "no such node")
        if node.attempt != attempt:
            raise _attempt_cas_409(nid, attempt, node.attempt,
                                   "The node was reset before its recorded configuration was read.")
        eval_cmd, eff_cfg = _attempt_eval_command_and_effective_config(rd, nid, attempt)
        result = runtime_params(node, workdir=_node_dir(rd, nid),
                                edit_surface=_task_edit_surface(rd),
                                eval_command=eval_cmd, effective_config=eff_cfg)
        _assert_historical_generation(rd, expected_generation)
        current = srv.state(rd).nodes.get(nid)
        if current is None or current.attempt != attempt or current.tombstoned:
            raise _attempt_cas_409(nid, attempt, current.attempt if current else None,
                                   "The node changed while its configuration was read.")
        result["run_generation"] = generation
        return result

    @router.get("/api/runs/{run_id}/nodes/{nid}/logs")
    def node_logs(run_id: str, nid: int, tail: int = 200_000,
                  attempt: Optional[int] = Query(default=None, ge=0),
                  expected_generation: Optional[str] = Query(default=None)):
        """Live training/eval logs for a node — the streamed stdout/stderr of its eval + setup
        subprocesses. `tail` caps bytes returned (from the end) so the UI can poll cheaply. Empty
        strings when a log doesn't exist yet.

        A SINGLE-command eval tees to `eval.log`; a MULTI-STAGE eval (data_prep → train → score) tees
        each stage to its OWN `<stage>.log` (command_eval `_log(f"{name}.log")`) and never writes
        `eval.log`. So `eval` carries ONLY eval.log's tail (empty for a multi-stage node — deliberately
        NO fallback duplication into it), and the per-stage tails come back as the ordered `stages`
        map, which the UI's log panel renders per stage."""
        rd = _run_dir(run_id)
        before_generation = _begin_trace_read(
            rd, expected_generation, reading="node logs", subject="its node logs")
        current_attempt = _cached_node_attempt(rd, nid)
        legacy_node_identity = None
        if current_attempt is None:
            # Pre-lifecycle event logs still own useful attempt-zero stdout. Accept that narrow
            # compatibility shape only when its physical node directory is positively bound to this
            # run; the receipt is rechecked below so a reset/path replacement cannot publish bytes.
            legacy_node_identity = _legacy_node_log_dir_identity(rd, nid)
            if legacy_node_identity is None:
                raise HTTPException(404, "no such node")
            current_attempt = 0
        if attempt is not None and attempt != current_attempt:
            raise _attempt_cas_409(nid, attempt, current_attempt,
                                   "The node was reset before its logs were read.")
        nd = _node_dir(rd, nid)
        # Clamp the client-controlled tail so a hostile/large value can't force an unbounded read; and
        # seek to the tail instead of read_bytes() so we never pull a multi-GB training log into RAM.
        # Per-stage logs — a multi-stage eval tees each stage to `<name>.log`. Bound the set to the
        # node's DECLARED stages, in pipeline order. NOT a bare `*.log` glob: that would surface any
        # stray log the training code writes to its cwd (a framework's own debug.log) as a phantom
        # stage band, and let an unbounded file count inflate the response. Each `<name>.log` is
        # tailed independently (a missing/racing one just yields "").
        # OPERATOR-declared stages first: when the task's `cmd` carries VALID `stages`, those ARE the
        # canonical pipeline (Engine._resolve_stages ignores the Developer's manifest) and no `score`
        # stage is appended — the LAST operator stage prints the metric. Their names come from the
        # run's verbatim task.snapshot.json (normalize_task maps composable `cmd` → `eval`,
        # validate_stages vets the list the same way the engine does), memoized on the snapshot's
        # stat identity (a rewrite self-invalidates) — so live logs surface for operator cmd.stages
        # pipelines too, the very mode the per-stage logs fix targeted (mega-review D7). list() the
        # cached tuple: the fallback below appends "score", which must never leak into the cache.
        stage_names: list[str] = list(_operator_stage_names(rd))
        if not stage_names:
            # Single-command cmd (or an INVALID operator stage list — engine parity: it too ignores
            # a bad list and takes this path): the Developer's `looplab_stages.json` manifest
            # declares the PRECEDING stages, and the engine appends the protected, operator-owned
            # `score` stage after them. Re-read EVERY poll, never memoized — the manifest is written
            # mid-node by the STAGES phase, so it can appear between polls and differs per node.
            try:
                from looplab.runtime.command_eval import materialized_stages
                # Through the shared hardened reader, bounded (review 2026-09-22, SRV2-03): the
                # manifest sits in the candidate's cwd, and `read_text` on a FIFO planted under its
                # name pinned this poll's thread before a single log was tailed.
                raw = (read_bounded_regular_file(
                    nd / "looplab_stages.json", _STAGE_MANIFEST_MAX_BYTES + 1)
                    if nd is not None else None)
                if raw is not None and len(raw) <= _STAGE_MANIFEST_MAX_BYTES:
                    clean = materialized_stages(json.loads(raw.decode("utf-8")))
                    stage_names = [str(s["name"]) for s in clean] if clean else []
            except (OSError, ValueError, TypeError):
                pass
            if "score" not in stage_names:  # the engine appends a protected `score` stage post-manifest
                stage_names.append("score")
        # `tail` is a per-log convenience limit, but the HTTP response itself also needs one hard
        # envelope. Divide the existing byte cap across declared stages plus eval/setup/run setup, so
        # a valid many-stage pipeline cannot multiply a 5 MB query into an 80+ MB response.
        requested_n = min(max(0, tail), _LOG_TAIL_MAX)
        file_slots = max(1, len(stage_names) + 3)
        n = min(requested_n, _LOG_TAIL_MAX // file_slots)

        def _tail(name: str, base: Optional[Path] = nd) -> str:
            # THE SHARED HARDENED READER (review 2026-09-22, SRV2-03). This resolved the name and
            # then `open(p, "rb")`-ed it: every log here is in the candidate's cwd, so a FIFO planted
            # as `setup.log` pinned this polled request thread forever, and a log SYMLINK was
            # followed wherever it led inside the resolved node directory — which was itself
            # resolved first, so a linked node directory led anywhere. `read_bounded_regular_file`
            # refuses a link, a FIFO, a device or a directory at once and reads `n` bytes from the
            # end; `_node_dir` has already refused a linked node directory. Names are direct
            # children, not paths (stage names are slugs, but the rule is stated here too).
            if base is None or Path(name).name != name:
                return ""
            data = read_bounded_regular_file(base / name, n, tail=True)
            return "" if data is None else data.decode("utf-8", "replace")

        stages = {name: body for name in stage_names if (body := _tail(f"{name}.log"))}
        # run_setup.log lives in the RUN dir (shared setup), not the node dir. Tail-cap it like every
        # other log here (seek-to-end, byte-bounded) instead of read_text()-ing the whole file into RAM
        # on every poll — a verbose dependency-install log would otherwise defeat the tail cap.
        payload = {"eval": _tail("eval.log"), "stages": stages, "setup": _tail("setup.log"),
                   "run_setup": _tail("run_setup.log", rd)}
        _assert_trace_reset_clear(rd)
        after_generation = srv.commands.readable_run_generation(rd)
        after_attempt = _cached_node_attempt(rd, nid)
        if legacy_node_identity is not None:
            after_legacy_identity = _legacy_node_log_dir_identity(rd, nid)
            if after_legacy_identity != legacy_node_identity:
                after_attempt = None
            elif after_attempt is None:
                after_attempt = 0
        if (after_generation != before_generation
                or (expected_generation is not None
                    and after_generation != expected_generation)):
            raise generation_conflict(
                "The run was reset or replaced while its node logs were being read.",
                expected=expected_generation or before_generation or None,
                current=after_generation or None,
                remediation="Reload run state and request the current generation.")
        if after_attempt != current_attempt:
            # NOT `_assert_attempt_unchanged`: this route's `after_attempt` carries the legacy
            # log-directory identity recheck above (a replaced directory reads as None), so the
            # value being compared is not the plain settled lifecycle the helper re-reads.
            raise _attempt_cas_409(nid, current_attempt, after_attempt,
                                   "The node was reset while its logs were being read.")
        return {**payload, "node_id": nid, "attempt": current_attempt,
                "run_generation": after_generation or None}

    @router.get("/api/runs/{run_id}/nodes/{nid}/metrics")
    def node_metrics(run_id: str, nid: int,
                     attempt: Optional[int] = Query(default=None, ge=0),
                     expected_generation: Optional[str] = Query(default=None)):
        """Online metric SERIES a node's training logged — every scalar (loss, each recall@k, grad
        norms, lr, …), not just the objective — read via the pluggable metrics adapters (TensorBoard
        today). The response is fenced to run generation + ``node_id`` + lifecycle ``attempt``;
        reset-era points are excluded by the engine's attempt receipt. Empty until current-attempt
        logs appear. A replaced run is refused before and after the adapter read."""
        from looplab.serve.metrics_adapters import fenced_node_metrics
        rd = _run_dir(run_id)
        before_generation = _begin_trace_read(
            rd, expected_generation, reading="metric evidence", subject="its metric evidence")
        current_attempt = _node_attempt(srv.state(rd), nid)
        if current_attempt is None:
            raise HTTPException(404, "no such node")
        if attempt is not None and attempt != current_attempt:
            raise _attempt_cas_409(nid, attempt, current_attempt,
                                   "The node was reset before its metric evidence was read.")
        node_dir = _node_dir(rd, nid)
        m = fenced_node_metrics(node_dir, current_attempt) if node_dir is not None else {}
        # This route folds fresh state rather than reading the payload cache, and an absent node is a
        # 404 above rather than attempt zero, so it keeps its own re-read (see the settle note on
        # `_assert_attempt_unchanged`) and shares only the refusal body.
        after_attempt = _node_attempt(srv.state(rd), nid)
        generation = _finish_trace_read(rd, before_generation, expected_generation)
        if after_attempt != current_attempt:
            raise _attempt_cas_409(nid, current_attempt, after_attempt,
                                   "The node was reset while its metric evidence was being read.")
        return {"node_id": nid, "attempt": current_attempt,
                "run_generation": generation or None, "metrics": m}

    def _settle_window_anchor(rd: Path, before: Optional[str], *, nid: int,
                              generation: int) -> Optional[str]:
        """Settle `?before=` for BOTH per-node trace surfaces, or refuse it.

        The anchor is what turned the node trace window from a tail into something an operator can
        aim (see `traceview.settle_trace_anchor` for the measurement it exists for). Two rules, and
        both are load-bearing:

        * ABSENT/blank means "no anchor" — the tail, the behaviour every caller had before this
          existed;
        * anything else that does not resolve inside the selected NODE LIFECYCLE is REFUSED, never
          degraded to the tail. Run-global membership is not enough: spans.jsonl file offsets are
          global, so another node's valid id would cut this node at a foreign position and publish a
          plausible wrong prefix under the episode label the operator picked. Degrading would answer
          with the node's NEWEST spans under that same label. Both are worse than an empty panel — the
          same reasoning `ui/src/traceProjection.js::traceForAttempt` states for a historical attempt.
          The remedy is real (re-read this experiment's episode map), so this is an actionable 409.
        """
        from looplab.events.span_index import get_index
        from looplab.events.traceview import settle_trace_anchor
        if before is None or not str(before).strip():
            return None
        anchor = settle_trace_anchor(before)
        idx = get_index(rd / "spans.jsonl") if anchor is not None else None
        if (anchor is None or idx is None
                or not idx.has_node_span(nid, anchor, generation=generation)):
            raise HTTPException(409, {
                "code": "trace_anchor_unknown",
                "before": anchor,
                "message": "That step is not in this experiment lifecycle's trace, so the window "
                           "cannot be placed on it.",
                "remediation": "Reload this experiment's episodes and pick one again.",
            })
        return anchor

    def _node_trace(rd: Path, nid: int, cap: Optional[int] = None, *,
                    attempt: int = 0, before: Optional[str] = None) -> dict:
        try:
            # light=True: the tree carries structure + tokens + timing but NOT prompts/outputs. The UI
            # fetches a bounded/redacted observation projection lazily via /spans/{sid} when expanded,
            # so a heavily-repaired node's trace stays small and its omission receipt remains explicit.
            # `srv.node_trace_view` builds over ONLY this node's spans via the light span INDEX (in-
            # memory, O(node) — not the whole-run tree), so a 1 GB, 4000-node run's node trace is ~ms.
            tv = srv.node_trace_view(rd, nid, cap=cap, generation=attempt, before=before)
            return {"node_id": nid, "attempt": attempt, "before": before,
                    "schema": tv.get("schema"),
                    "nodes": tv.get("nodes", {}).get(str(nid), []),
                    "rollup": tv.get("rollups", {}).get(str(nid), {}),
                    "summary": tv.get("summary", {}),
                    "projection": tv.get("projection", {})}
        except Exception:  # noqa: BLE001
            return {"node_id": nid, "attempt": attempt, "before": before,
                    **_trace_unavailable(nodes=[], rollup={}, summary={})}

    @router.get("/api/runs/{run_id}/nodes/{nid}/trace")
    def node_trace(run_id: str, nid: int, limit: int = Query(default=0, ge=0),
                   attempt: Optional[int] = Query(default=None, ge=0),
                   before: Optional[str] = Query(default=None),
                   expected_generation: Optional[str] = Query(default=None)):
        """The LIGHT trace tree for ONE node — the hot path for expanding a node's trace card. Reads
        only that node's spans via the index (O(node)), so the UI can fetch a node's trace lazily on
        expand instead of loading (and re-rendering) the whole-run timeline for a 4000-node run.

        `limit` (>0) is the UI's "load more spans" control: it raises this node's span ceiling on demand
        (default 512, clamped to TRACE_NODE_SPAN_CAP_MAX in node_trace_view); 0/absent keeps the default.
        A negative limit is refused at the boundary (422) rather than silently read as the default — the
        same wire contract as the conversation twin, so both pagers fail loudly on a client defect.

        `before` (a span id from `/nodes/{nid}/episodes`) MOVES that window instead of growing it: the
        same `limit` spans, ending at the anchored step. It is the half `limit` cannot do — a bigger
        limit is the same tail — and it is what makes an early repair on a long node reachable at
        all. Echoed back so a surface can fence a late response from a previous anchor."""
        rd = _run_dir(run_id)
        before_generation = _begin_trace_read(
            rd, expected_generation, reading="its node trace", subject="its node trace")
        observed_attempt = _cached_node_attempt(rd, nid)
        current_attempt = observed_attempt if observed_attempt is not None else 0
        # Setup/pseudo-node and legacy trace rows have no folded lifecycle marker and therefore use
        # attempt zero.  An EXPLICIT EARLIER attempt is a HISTORICAL READ and is served as asked:
        # each inline repair/reset opens a new generation, `spans.jsonl` is append-only, and the
        # index fences a trace by its ROOT's generation (`span_index._rows_for_node`), so an
        # abandoned attempt's spans are exactly separable and the response echoes the attempt it
        # served.  Refusing it is what made a repaired node's EARLIER traces — the ones that actually
        # crashed — unopenable: the Inspector's attempt picker and every historical Dock event row
        # send exactly this parameter, and both got a 409 that renders as "Trace unavailable".  The
        # Dock has sent it since before the refusal existed, so this is a restored contract, not a
        # new one.  What stays refused is an attempt this node has NEVER reached: no such lifecycle
        # exists, and answering it with the current one would publish live spans under a future label.
        if attempt is not None and attempt > current_attempt:
            raise _attempt_cas_409(nid, attempt, current_attempt,
                                   "The node was reset before its trace was read.")
        attempt = current_attempt if attempt is None else attempt
        # Settle only after the requested lifecycle is known: an anchor is valid for this exact
        # node/attempt, not merely because the same id exists somewhere in the run-wide index.
        anchor = _settle_window_anchor(rd, before, nid=nid, generation=attempt)
        # 0/absent settles to the default inside `node_trace_view` — the one settle rule owns it, so
        # this route does not get a second opinion about what an unrequested window means.
        payload = _node_trace(rd, nid, cap=limit, attempt=attempt, before=anchor)
        _assert_trace_reset_clear(rd)
        # The post-read CAS is UNCHANGED and stays unconditional: a lifecycle that moves under the
        # read is still refused, for a historical selection too.  Relaxing it as well would be a
        # second contract change bought for nothing — the client already recovers a superseded read
        # (`useTraceRetry`), and this fence is what the reset-safety tests drive.
        _assert_attempt_unchanged(rd, nid, current_attempt,
                                  message="The node was reset while its trace was being read.")
        after_generation = srv.commands.readable_run_generation(rd)
        if (after_generation != before_generation
                or (expected_generation is not None
                    and after_generation != expected_generation)):
            raise generation_conflict(
                "The run was reset or replaced while its node trace was being read.",
                expected=expected_generation or before_generation or None,
                current=after_generation or None,
                remediation="Reload run state and request the current generation.")
        return _trace_response({**payload, "run_generation": after_generation or None})

    @router.get("/api/runs/{run_id}/nodes/{nid}/episodes")
    def node_episodes_route(run_id: str, nid: int,
                            limit: int = Query(default=TRACE_NODE_EPISODE_CAP, ge=1,
                                               le=TRACE_NODE_EPISODE_CAP),
                            before: Optional[str] = Query(default=None),
                            snapshot: Optional[str] = Query(default=None),
                            attempt: Optional[int] = Query(default=None, ge=0),
                            expected_generation: Optional[str] = Query(default=None)):
        """THE MAP of one node's trace: every episode (band) it recorded, with none of their contents.

Historical incident details omitted.

        Cheap by construction: the map comes from the in-memory light index and reads no
        spans.jsonl bytes (measured 82 ms for 7,048 bands). A response is nevertheless capped at
        10,000 rows; ``before`` is an exclusive cursor over that node lifecycle so a larger history
        remains reachable in bounded responses. ``snapshot`` carries the first page's newest anchor
        through the walk, excluding normal live appends from later pages. It is a READ of the current
        lifecycle by default and takes the same `attempt` a historical read takes, so the map and the
        window it aims always describe one generation."""
        rd = _run_dir(run_id)
        before_generation = _begin_trace_read(rd, expected_generation)
        current_attempt = _cached_node_attempt(rd, nid)
        current_attempt = current_attempt if current_attempt is not None else 0
        # Same restored contract as the two window routes: an EARLIER attempt is a historical read
        # served as asked, an attempt this node never reached is refused. A map of a lifecycle that
        # does not exist would be a map of the current one under a false label.
        if attempt is not None and attempt > current_attempt:
            raise _attempt_cas_409(nid, attempt, current_attempt,
                                   "The node was reset before its episodes were read.")
        read_attempt = current_attempt if attempt is None else attempt
        cursor_error = None
        try:
            payload = srv.node_episode_map(
                rd, nid, generation=read_attempt, cap=limit, before=before, snapshot=snapshot)
        except TraceEpisodeCursorUnknown as exc:
            cursor_error = exc
            payload = None
        except Exception:  # noqa: BLE001 - an unreadable index is an unavailable map, never an empty one
            payload = {"node_id": str(nid), **_trace_unavailable(episodes=[])}
        # The same post-read lifecycle CAS the window routes apply: a reset landing under this read
        # abandons every anchor in the map, and publishing them would hand the operator seek keys
        # into a lifecycle that no longer exists.
        _assert_attempt_unchanged(rd, nid, current_attempt,
                                  message="The node was reset while its episodes were being read.")
        generation = _finish_trace_read(rd, before_generation, expected_generation)
        # Lifecycle/run fences dominate cursor failure: a reset can make a previously valid cursor
        # disappear while this read is deriving bands, and that is a superseded read rather than an
        # operator choosing an invalid key. Only report the cursor once the surrounding snapshot is
        # proven unchanged.
        if cursor_error is not None:
            raise HTTPException(409, {
                "code": "trace_episode_cursor_unknown",
                "before": cursor_error.before,
                "cursor_field": cursor_error.field,
                "message": "That episode cursor is not in this node lifecycle, so an older page "
                           "cannot be selected from it.",
                "remediation": "Reload this experiment's episodes and request the older page again.",
            }) from cursor_error
        return _trace_response({**payload, "node_id": str(nid), "attempt": read_attempt,
                                "run_generation": generation or None})

    @router.get("/api/runs/{run_id}/spans/{sid}")
    def span_io(run_id: str, sid: str,
                expected_generation: Optional[str] = Query(default=None)):
        """Bounded, redacted I/O projection for one observation; raw diagnostics stay in spans.jsonl."""
        rd = _run_dir(run_id)
        before_generation = _begin_trace_read(rd, expected_generation)
        try:
            # Seek straight to the span's byte offset via the index instead of scanning the whole
            # (up to 1 GB) spans.jsonl for one span. Falls back to a scan if the index lacks it (a
            # span past the indexed tail, a foreign/torn file) so nothing is ever unreachable.
            from looplab.events.span_index import get_index
            from looplab.events.traceview import (
                TRACE_DETAIL_SPAN_CAP, _cap_span_io, _cap_str, _normalize_span)
            idx = get_index(rd / "spans.jsonl")
            s = idx.full_span(sid) if idx is not None else None
            indexed_span = s is not None
            # Scan only what the index does NOT cover. Everything before `covers` was already
            # searched by `full_span` above, so re-walking it can only ever find nothing — and `sid`
            # is an unvalidated path param, so every bogus id used to walk the whole file. With an
            # index the window is the few just-appended lines the fallback exists for; without one
            # (a foreign or unparseable spans.jsonl) `_scan_span_tail`'s line cap bounds it.
            if s is None:
                raw_span = _scan_span_tail(
                    rd / "spans.jsonl", sid,
                    int(getattr(idx, "covers", 0) or 0) if idx is not None else 0,
                    expected_identity=(getattr(idx, "identity", None)
                                       if idx is not None else None))
                if raw_span is not None:
                    s = _normalize_span(raw_span)
            if s is not None:
                a = s.get("attributes") or {}
                trace_spans = []
                trace_total = (idx.trace_span_count(s.get("trace_id"))
                               if idx is not None and indexed_span else None)
                # Delta-encoded generation: reconstruct its input from a bounded trace window, then
                # project it through the per-message/per-span caps below.
                # (tracing stores only the per-turn delta to keep spans.jsonl ~6x smaller) — so the
                # expanded observation shows the retained diagnostic input projection. No-op for
                # tools/old logs; capture-time filtering and response caps still apply.
                if s.get("kind") == "generation" and "input_carry" in a:
                    from looplab.events.traceview import hydrate_inputs
                    tid = s.get("trace_id")
                    trace_spans = (idx.full_spans_for_trace(
                        tid, TRACE_DETAIL_SPAN_CAP, anchor_sid=sid) if idx is not None else [s])
                    # `s` may be a just-appended span past the indexed tail (found via the scan fallback
                    # above but absent from the index snapshot) — include it so its own delta joins the
                    # chain and reconstruction resolves, instead of returning the raw delta until top-up.
                    if not any(c.get("span_id") == sid for c in trace_spans):
                        trace_spans = trace_spans + [s]
                    s = next((h for h in hydrate_inputs(trace_spans) if h.get("span_id") == sid), s)
                s = _cap_span_io(s)
                projection = dict(s.get("_projection") or {})
                # Snapshot the selected span's own omission truth BEFORE folding in
                # trace cardinality. Hidden siblings make the aggregate response partial, but they
                # do not make this span's bounded input/output projection incomplete.
                detail_truncated = projection.get("truncated") is True
                projection["detail_truncated"] = detail_truncated
                visible = len(trace_spans) if trace_spans else 1
                if trace_total is None:
                    projection.update({
                        "trace_cardinality_unavailable": True,
                        "truncated": True,
                    })
                else:
                    trace_total = max(visible, trace_total)
                    omitted_trace_spans = max(0, trace_total - visible)
                    siblings_elided = omitted_trace_spans > 0
                    projection.update({
                        "trace_total_spans": trace_total,
                        "trace_visible_spans": visible,
                        "omitted_trace_spans": omitted_trace_spans,
                        "siblings_elided": siblings_elided,
                        "truncated": detail_truncated or siblings_elided,
                    })
                payload = {"schema": TRACE_PROJECTION_SCHEMA, "span_id": s.get("span_id"),
                        "name": s.get("name"), "kind": s.get("kind"),
                        "attributes": s.get("attributes") or {}, "events": s.get("events") or [],
                        "duration_s": s.get("duration_s"), "status": s.get("status"),
                        "projection": projection}
                generation = _finish_trace_read(
                    rd, before_generation, expected_generation)
                return {**payload, "run_generation": generation or None}
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001
            pass
        try:
            safe_sid = _cap_str(sid, 256)
        except Exception:  # noqa: BLE001
            safe_sid = ""
        generation = _finish_trace_read(rd, before_generation, expected_generation)
        return {**_trace_unavailable(span_id=safe_sid, attributes={}, events=[]),
                "run_generation": generation or None}

    @router.get("/api/runs/{run_id}/trace/tail")
    def trace_tail(run_id: str, limit: int = 30,
                   expected_generation: Optional[str] = Query(default=None)):
        """LIVE 'what is the agent doing right now' feed: the most recent generation (LLM thinking/
        output) + tool (name + args) observations, newest last. Powers the Dock's live-trace disclosure
        so a user can watch the agent reason/act during a coarse 'Thinking…'/'Planning…' status instead
        of only seeing the label. Reads just the TAIL of spans.jsonl (bounded regardless of run length);
        text is capped here; /spans/{sid} exposes a larger bounded/redacted detail projection."""
        rd = _run_dir(run_id)
        before_generation = _begin_trace_read(
            rd, expected_generation, reading="its live trace", subject="its live trace")

        def _generation_bound(payload: dict) -> dict:
            """Publish only a snapshot whose run identity stayed stable for the whole read."""
            _assert_trace_reset_clear(rd)
            after_generation = srv.commands.readable_run_generation(rd)
            if (after_generation != before_generation
                    or (expected_generation is not None
                        and after_generation != expected_generation)):
                raise generation_conflict(
                    "The run was reset or replaced while its live trace was being read.",
                    expected=expected_generation or before_generation or None,
                    current=after_generation or None,
                    remediation="Reload run state and request the current generation.")
            payload["run_generation"] = after_generation or None
            return payload
        # Default poll stays small (the Dock polls limit=40); the ceiling is raised so the UI's
        # "load earlier spans" control can page further back through history on explicit demand. The
        # backward scan below is still bounded by _MAX_TAIL (8 MiB), so a larger limit never re-reads
        # an unbounded file — it just surfaces more of the already-bounded tail window.
        limit = max(1, min(int(limit or 30), 400))
        # Read BACKWARD from EOF until we have `limit` complete generation/tool observations (or hit a
        # hard ceiling), instead of a fixed 256KB window. A single span line can be 100KB+ (a
        # repo-Developer generation carries the whole prompt+output on it), so a fixed window could land
        # ENTIRELY inside one line and return an empty feed during the heavy generations a user most
        # wants to watch. The hard ceiling ensures a multi-MB spans.jsonl is never re-parsed in full on
        # every poll.
        # Collected newest -> oldest while the file is scanned backwards, then reversed for the wire.
        # Keeping only qualifying observations means a dense tail of operation spans cannot consume the
        # generation/tool limit and hide the activity immediately before it.
        recent: list[dict] = []
        from looplab.events.traceview import (
            _cap_str, _finite_number, _normalize_span)
        _CHUNK = 262144
        _MAX_TAIL = 8 * 1024 * 1024
        source_truncated = False
        p = rd / "spans.jsonl"

        def _observation(line: bytes) -> Optional[dict]:
            """Project one complete physical line, or None when it is not a live observation."""
            if not line.strip():
                return None
            try:
                s = json.loads(line)
            except (ValueError, TypeError):
                return None
            s = _normalize_span(s)
            if s is None or s.get("kind") not in ("generation", "tool"):
                return None
            a = s.get("attributes") if isinstance(s.get("attributes"), dict) else {}
            node_id = a.get("node_id")
            if not ((isinstance(node_id, int) and not isinstance(node_id, bool)
                     and 0 <= node_id <= (1 << 63) - 1)
                    or (isinstance(node_id, str) and 0 < len(node_id) <= 128)):
                node_id = None
            elif isinstance(node_id, str):
                node_id = _cap_str(node_id, 128)
            it = {"span_id": s.get("span_id"), "kind": s.get("kind"),
                  "node_id": node_id,
                  "start": _finite_number(s.get("start"), maximum=1e15),
                  "duration_s": _finite_number(s.get("duration_s"), nonnegative=True, maximum=1e15),
                  "status": _cap_str(str(s.get("status") or ""), 32)}
            if s.get("kind") == "generation":
                it["model"] = _cap_str(str(a.get("model") or ""), 160)
                txt = a.get("thinking") or a.get("output") or ""
                it["text"] = _cap_str(txt, 500) if isinstance(txt, str) else ""
            else:
                it["tool"] = _cap_str(str(a.get("tool") or ""), 128)
                inp = a.get("input")
                if isinstance(inp, dict):
                    arg = inp.get("path") or inp.get("pattern") or inp.get("query") \
                        or inp.get("command") or inp.get("root") or ""
                    it["arg"] = _cap_str(str(arg), 160)
                it["output"] = _cap_str(str(a.get("output") or ""), 200)
            return it

        try:
            # Read at most the exact 8 MiB suffix. `pending` holds fragments of ONE line in reverse
            # chunk order; it is joined only once, when the preceding newline (or BOF) is reached. This
            # keeps a multi-chunk generation line linear instead of repeatedly prepending/copying the
            # whole accumulated suffix (`blob = chunk + blob`).
            # Open first and derive the snapshot size from THIS hardened descriptor.  Besides the
            # reset-safe single-inode snapshot, nofollow+nlink/type checks keep this public polling
            # route from becoming a cross-run/external-file reader or blocking on a crafted FIFO.
            with open_private_trace_file(p, open_file=open) as f:
                descriptor_stat = os.fstat(f.fileno())
                sz = descriptor_stat.st_size
                lower = max(0, sz - _MAX_TAIL)
                source_truncated = lower > 0
                start = sz
                pending: list[bytes] = []
                at_eof = True
                stopped = False
                while start > lower and not stopped:
                    step = min(_CHUNK, start - lower)
                    start -= step
                    f.seek(start)
                    chunk = f.read(step)
                    if len(chunk) != step:
                        raise OSError(
                            f"short read of trace tail: expected {step} bytes, got {len(chunk)}")
                    right = len(chunk)
                    while True:
                        newline = chunk.rfind(b"\n", 0, right)
                        if newline < 0:
                            if right:
                                pending.append(chunk[:right])
                            break
                        fragment = chunk[newline + 1:right]
                        if fragment:
                            pending.append(fragment)
                        line = b"".join(reversed(pending)) if pending else b""
                        pending.clear()

                        # The bytes after the first newline seen from EOF are a torn final row unless
                        # the snapshot ended in a newline (in that case `line` is simply empty). A span
                        # is published only by its terminating newline, so never surface that fragment.
                        eof_fragment = at_eof
                        at_eof = False
                        if eof_fragment and line:
                            source_truncated = True
                        elif (item := _observation(line)) is not None:
                            recent.append(item)
                            if len(recent) >= limit:
                                # We stopped inside this chunk. Any bytes before the selected row are an
                                # uninspected source prefix even when the 8 MiB byte ceiling was not hit.
                                source_truncated = source_truncated or start > 0 or newline > 0
                                stopped = True
                        right = newline
                        if stopped:
                            break

                # BOF completes the first physical line without a preceding newline. So does an exact
                # suffix boundary whose immediately preceding byte is a newline: without that one-byte
                # probe, a complete qualifying row of exactly _MAX_TAIL bytes is silently dropped just
                # because its first byte happens to equal `lower`.
                boundary_completes_line = start == 0
                if not stopped and pending and start == lower and lower > 0:
                    f.seek(lower - 1)
                    boundary = f.read(1)
                    if len(boundary) != 1:
                        raise OSError("short read while validating trace-tail boundary")
                    boundary_completes_line = boundary == b"\n"

                # The sole exception is a one-line file with no final newline: that is the same torn
                # EOF row handled above and remains invisible.
                if not stopped and pending and boundary_completes_line:
                    line = b"".join(reversed(pending))
                    if at_eof:
                        source_truncated = True
                    elif (item := _observation(line)) is not None:
                        recent.append(item)

                # open_private_trace_file rechecks path↔descriptor identity, type and link ownership
                # when this block exits. A generation check alone cannot see the reset phase where
                # spans.jsonl was replaced before its first new event.
        except FileNotFoundError:
            # Only INITIAL absence reaches this branch. The helper translates disappearance after
            # lstat/open into ESTALE, so a reset race cannot be laundered into exact-empty evidence.
            return _generation_bound({
                "schema": TRACE_PROJECTION_SCHEMA, "tail": [],
                "projection": {"schema": TRACE_PROJECTION_SCHEMA,
                               "truncated": False, "source_truncated": False,
                               "visible_spans": 0, "omitted_spans": 0},
            })
        except OSError:
            # The source existed at the initial lookup but became unreadable/vanished before or
            # during the snapshot read. Its cardinality is unavailable, not exact zero.
            return _generation_bound(_trace_unavailable(tail=[]))
        shown = list(reversed(recent))             # append/file order: oldest -> newest
        omitted = 0                                # older qualifying rows were not inspected/countable
        return _generation_bound({
            "schema": TRACE_PROJECTION_SCHEMA, "tail": shown,
            "projection": {"schema": TRACE_PROJECTION_SCHEMA,
                           "truncated": source_truncated or omitted > 0,
                           "source_truncated": source_truncated,
                           "visible_spans": len(shown), "omitted_spans": omitted},
        })

    @router.get("/api/runs/{run_id}/nodes/{nid}/conversation")
    def node_conversation(run_id: str, nid: int, request: Request, response: Response,
                          limit: int = Query(default=0, ge=0),
                          attempt: Optional[int] = Query(default=None, ge=0),
                          before: Optional[str] = Query(default=None),
                          expected_generation: Optional[str] = Query(default=None)):
        """The node's trace as a LINEAR, de-duplicated conversation: the system+user request shown
        once per sub-loop, then each generation's delta (reasoning + text + tool calls) interleaved
        with the tool executions — so the agent's activity reads without the recorded tree's per-turn
        re-send of the whole message history. All text remains bounded/redacted for the browser.

        `limit` (>0) is the Inspector's "load more" control, the conversation twin of the one on
        `/trace`: it raises this node's conversation WINDOW — spans read, plus the stage/turn render
        caps derived from it (`conversation_render_caps`) — on demand. 0/absent keeps the default
        window; anything above TRACE_NODE_SPAN_CAP_MAX clamps to it (`settle_node_span_cap`), which
        is the same ceiling the span tree pages against. A NEGATIVE limit is refused at the boundary
        (422) rather than silently read as "default": it can only be a client defect, and a paging
        control that quietly ignores its own argument is how a dead pager looks from the outside.

        ``attempt`` binds this view to the lifecycle rendered by the Inspector, and is checked
        before and after the read. An EXPLICIT EARLIER attempt is a HISTORICAL READ, served as asked
        and echoed back — the same rule as the span-tree twin, because these are two VIEWS of one
        trace surface and the Inspector's attempt picker switches between them over one selection.
        Only an attempt this node has never REACHED is refused. Old attempts are never silently
        concatenated into the current conversation: the generation fence applies to the span window
        itself (`node_window_snapshot` / `full_spans_for_node`).

        This paragraph used to say old attempts were reachable "through attempt-history evidence
        rather than" here — the pre-relaxation contract, left behind when the `!=` fence became `>`.
        Reading it as current would invite restoring a refusal that breaks the Inspector's attempt
        picker and every historical Dock event row.

Historical incident details omitted.

        Successful stable snapshots carry an opaque ``cursor`` equal to their ETag. A caller may
        return it as ``If-None-Match``; an unchanged node/generation/window then answers 304 before
        the full rows are read or the conversation is rebuilt. Legacy unconditional callers keep
        receiving the same 200 JSON envelope (with one additive cursor field)."""
        rd = _run_dir(run_id)
        before_generation = _begin_trace_read(
            rd, expected_generation, reading="its node conversation", subject="its conversation")
        # An EXPLICIT EARLIER attempt is a HISTORICAL READ, served as asked and echoed back — the
        # same rule as the span-tree twin above, because these are the two VIEWS of one trace
        # surface and the Inspector's attempt picker switches between them over one selection.  The
        # generation fence is applied to the span window itself (`node_window_snapshot` /
        # `full_spans_for_node`), so an abandoned attempt is never concatenated into the current one.
        # A node-less legacy trace belongs to attempt 0, matching the per-node trace/index
        # convention; an attempt this node has never reached is still refused.
        current_attempt = _cached_node_attempt(rd, nid)
        current_attempt = current_attempt if current_attempt is not None else 0
        if attempt is not None and attempt > current_attempt:
            raise _attempt_cas_409(
                nid, attempt, current_attempt,
                "The node was reset before its conversation evidence was read.")
        # What is READ vs what the lifecycle CAS fences: the span window, the validator and the
        # echoed identity all follow the REQUESTED generation, while `recheck_lifecycle` below keeps
        # fencing the node's CURRENT one exactly as before — so a reset landing under the read is
        # still a 409, for a historical selection too.
        read_attempt = current_attempt if attempt is None else attempt
        # Settle only after the requested lifecycle is known; a foreign node/generation's real span id
        # must not cut this node's globally ordered source rows at a plausible but unrelated position.
        anchor = _settle_window_anchor(rd, before, nid=nid, generation=read_attempt)

        from looplab.events.traceview import (
            TRACE_CONVERSATION_SPAN_CAP, build_conversation, load_spans, settle_node_span_cap)
        from looplab.events.span_index import get_index
        span_cap = settle_node_span_cap(limit, default=TRACE_CONVERSATION_SPAN_CAP)
        missing_revision = hashlib.sha256(b"looplab:conversation-source:missing:v1").hexdigest()
        trace_scalars = srv.trace_scalars(rd)

        def source_snapshot():
            """Cheap selected-row identity plus whether it may authorize a bodyless response."""
            observed = get_index(rd / "spans.jsonl")
            if observed is None:
                # `load_spans` below may observe a file created after this stat. Unknown lets its
                # projector derive the honest count instead of pinning that raced body to zero.
                return None, missing_revision, None, True
            revision, count, conditional_ok = observed.node_window_snapshot(
                nid, span_cap, generation=read_attempt, before=anchor)
            return observed, revision, count, conditional_ok

        def recheck_lifecycle() -> str | None:
            """The same post-read CAS also fences a bodyless conditional hit.

            The attempt is observed BEFORE the reset marker and the run generation and refused
            AFTER them, so this keeps its own re-read rather than calling
            `_assert_attempt_unchanged` — moving the observation past those two probes would change
            the instant the CAS is taken on a conditional hit. Only the refusal body is shared.
            """
            after_attempt = _cached_node_attempt(rd, nid)
            after_attempt = after_attempt if after_attempt is not None else 0
            _assert_trace_reset_clear(rd)
            after_generation = srv.commands.readable_run_generation(rd)
            if (after_generation != before_generation
                    or (expected_generation is not None
                        and after_generation != expected_generation)):
                raise generation_conflict(
                    "The run was reset or replaced while its conversation was being read.",
                    expected=expected_generation or before_generation or None,
                    current=after_generation or None,
                    remediation="Reload run state and request the current generation.")
            if after_attempt != current_attempt:
                raise _attempt_cas_409(
                    nid, current_attempt, after_attempt,
                    "The node was reset while its conversation evidence was being read.")
            return after_generation

        idx = None
        total = None
        source_revision = None
        source_conditional_ok = False
        try:
            idx, source_revision, total, source_conditional_ok = source_snapshot()
        except Exception:  # noqa: BLE001 - the projection below reports the unavailable source
            pass
        candidate_etag = (_conversation_etag(
            run_id, nid, before_generation, read_attempt, span_cap, source_revision,
            trace_run_id=trace_scalars.run_id, task_id=trace_scalars.task_id, before=anchor)
            if source_revision is not None else None)
        if source_conditional_ok and candidate_etag is not None and if_none_match(
                request.headers.get("if-none-match"), candidate_etag):
            # Re-observe both the selected content and lifecycle BEFORE deciding 304. The second
            # source read catches a relevant append/rewrite during the first comparison; the
            # lifecycle read catches even a very short reset that already removed its marker.
            try:
                idx, source_revision, total, source_conditional_ok = source_snapshot()
            except Exception:  # noqa: BLE001 - fall through to the unavailable 200 projection
                idx, source_revision, total, source_conditional_ok = None, None, None, False
            after_generation = recheck_lifecycle()
            trace_scalars = srv.trace_scalars(rd)
            refreshed_etag = (_conversation_etag(
                run_id, nid, after_generation, read_attempt, span_cap, source_revision,
                trace_run_id=trace_scalars.run_id, task_id=trace_scalars.task_id, before=anchor)
                if source_revision is not None else None)
            if source_conditional_ok and refreshed_etag is not None and if_none_match(
                    request.headers.get("if-none-match"), refreshed_etag):
                return Response(status_code=304, headers={
                    "Cache-Control": "no-store",
                    "ETag": refreshed_etag,
                })
            candidate_etag = refreshed_etag
        try:
            # Read only THIS node's traces' spans (by byte offset via the index), not the whole
            # spans.jsonl — a node's conversation on a 1 GB run no longer scans the entire file.
            if source_revision is None:
                idx, source_revision, total, source_conditional_ok = source_snapshot()
                candidate_etag = _conversation_etag(
                    run_id, nid, before_generation, read_attempt, span_cap, source_revision,
                    trace_run_id=trace_scalars.run_id, task_id=trace_scalars.task_id,
                    before=anchor)
            spans = (idx.full_spans_for_node(
                nid, span_cap, generation=read_attempt, before=anchor)
                if idx is not None else load_spans(rd / "spans.jsonl"))
            conversation = build_conversation(
                trace_scalars, spans, nid, total_spans=total, span_cap=span_cap,
                # The index already fenced before its row limit. The fallback receives the whole run,
                # so it must apply the same trace-root generation fence before its own tail cap.
                generation=read_attempt if idx is None else None,
                # Resolved over the WHOLE index, never over `spans`: a `?before=` anchor inside the
                # build ends the window before the `materialize_node` row that names it, and the
                # projection would then re-derive an empty map and drop the build it just read.
                # The fallback branch hands over the whole run and derives its own.
                claimed_traces=(idx.node_build_traces(nid, generation=read_attempt)
                                if idx is not None else None),
                # Both branches above return normalized projections, never raw durable dictionaries.
                _normalized=True)
        except Exception:  # noqa: BLE001
            conversation = _trace_unavailable(run_id=run_id, node_id=str(nid), stages=[])
        # A reset can win while offsets are read / the conversation is assembled. Re-read the folded
        # lifecycle after the slow work and refuse the whole payload rather than publishing attempt A
        # with attempt B's sidecar bytes. The UI treats this 409 as a stale observation and reloads.
        after_generation = recheck_lifecycle()
        stable_etag = None
        if not (conversation.get("projection") or {}).get("unavailable"):
            try:
                (_after_idx, after_source_revision, _after_total,
                 after_conditional_ok) = source_snapshot()
                after_trace_scalars = srv.trace_scalars(rd)
                after_etag = _conversation_etag(
                    run_id, nid, after_generation, read_attempt, span_cap,
                    after_source_revision, trace_run_id=after_trace_scalars.run_id,
                    task_id=after_trace_scalars.task_id, before=anchor)
                if (after_conditional_ok and candidate_etag is not None
                        and hmac.compare_digest(candidate_etag, after_etag)):
                    stable_etag = candidate_etag
            except Exception:  # noqa: BLE001 - a raced source gets a non-cacheable successful body
                pass
        response.headers["Cache-Control"] = "no-store"
        if stable_etag is not None:
            response.headers["ETag"] = stable_etag
        return {**conversation, "node_id": str(nid), "attempt": read_attempt, "before": anchor,
                "run_generation": after_generation or None, "cursor": stable_etag}

    # DEPRECATED in OpenAPI only — no behaviour change (review 2026-09-22, SRV2-09): no first-party
    # caller; absent from ui/src, the TUI and the CLI (grep-verified). Kept, not deleted: it is a
    # PUBLIC route, and the flag is the notice a caller this repository cannot see receives.
    @router.get("/api/runs/{run_id}/log", deprecated=True)
    def event_log(run_id: str, since: int = -1):
        """Raw event envelopes (for the activity feed + event/span explorer). `since` = exclusive
        seq lower bound. Returns the oldest-first envelopes past `since`, bounded by BOTH
        `_LEGACY_LOG_MAX_ROWS` rows and `_LEGACY_LOG_MAX_BYTES` of serialized response, so neither many
        rows nor a few very large events can be materialized whole into one response (OOM); an
        incremental caller pages forward by advancing `since`, and `/log-page` is the modern
        streaming-bounded transport. (`iter_event_jsonl` still reads each physical line whole, so a
        single pathological multi-GB event line is not bounded here — the writer bounds event size.)"""
        rd = _run_dir(run_id)
        # Defence-in-depth, mirroring /log-page: `run_dir` confines the directory, but a crafted
        # events.jsonl SYMLINK (e.g. inside an imported run bundle) could still escape the run dir.
        candidate = rd / "events.jsonl"
        if candidate.is_symlink() or rd not in candidate.resolve().parents:
            raise HTTPException(404, "no such run")
        # A row cap is not a memory cap: 100k large envelopes (or a few fat ones) still OOM under it.
        # Stop at whichever limit hits first — row count OR cumulative serialized bytes — so the flat
        # array a legacy caller receives is memory-bounded. iter_event_jsonl preserves batch-envelope
        # expansion; measuring the retained dicts is the response's own serialization cost.
        out: list = []
        budget = _LEGACY_LOG_MAX_BYTES
        try:
            for o in iter_event_jsonl(candidate):
                if not (isinstance(o, dict) and o.get("seq", -1) > since):
                    continue
                # MEASURE BEFORE RETAINING. Charging the budget after the append made this a soft
                # ceiling: the worst case was budget + one unbounded row, so a single imported/legacy
                # envelope larger than the whole budget was still materialized and returned whole. The
                # current writer's event cap bounds what WE write; it cannot prove an imported log obeys
                # it. An oversize row is replaced by a bounded marker that keeps its `seq`, so a paging
                # caller advancing `since` steps over it instead of stalling on it forever.
                size = len(json.dumps(o, default=str))
                if size > budget:
                    if not out:
                        out.append({"seq": o.get("seq"), "type": o.get("type"), "ts": o.get("ts"),
                                    "data": {"omitted": "event_too_large", "bytes": size}})
                    break
                out.append(o)
                budget -= size
                if len(out) >= _LEGACY_LOG_MAX_ROWS:
                    break
        except OSError as exc:
            # The same refusal `AppState.events` answers (review 2026-09-22, SRV2-04): this route
            # reads the RAW envelopes itself, so an existing-but-unreadable log was its bare 500.
            raise refusal("event_log_unreadable") from exc
        return out

    @router.get("/api/runs/{run_id}/log-page")
    def event_log_page(
            run_id: str,
            direction: str = "tail",
            limit: int = Query(DEFAULT_ROWS, ge=1, le=MAX_ROWS),
            byte_limit: int = Query(DEFAULT_BYTES, ge=MIN_BYTES, le=MAX_BYTES),
            cursor: Optional[str] = None,
            generation: Optional[str] = None,
            anchor_seq: Optional[int] = Query(None, ge=0)):
        """Bounded timeline transport. Cursors survive append and fail closed across run reset."""
        rd = _run_dir(run_id)
        candidate = rd / "events.jsonl"
        if candidate.is_symlink():
            raise HTTPException(404, "no such run")
        log_path = candidate.resolve()
        if rd not in log_path.parents:
            raise HTTPException(404, "no such run")
        return log_pages.page(
            log_path, direction=direction, limit=limit, byte_limit=byte_limit,
            cursor=cursor, generation=generation, anchor_seq=anchor_seq,
            source_integrity=srv.log_integrity(rd))

    def _assert_artifact_generation(rd: Path, expected: str, *, phase: str) -> str:
        if _RUN_GENERATION_RE.fullmatch(expected) is None:
            raise HTTPException(400, {
                "code": "invalid_run_generation",
                "message": "expected_generation must be the exact generation returned by run state.",
                "remediation": "Reload the run before requesting its files.",
            })
        # NO COMMAND SEQUENCER (2026-09-06, doc 52 row 5): the same reasoning as
        # `_assert_historical_generation` — every caller takes this fence BEFORE and AFTER its read,
        # and that CAS across the read is what makes the read correct; the exclusive lock only made
        # the Files surface 503 whenever a writer held the run.
        rd, current = srv.commands.generation_fence(rd)
        if current != expected:
            raise generation_conflict(
                f"The run was reset or replaced {phase} its files were read.",
                expected=expected, current=current or None,
                remediation="Reload Files and request only the current run generation.")
        return current

    def _artifact_attempt_conflict(node_id: int, expected_attempt: Optional[int],
                                   current_attempt: Optional[int], message: str) -> None:
        # The same refusal body as the trace family, with the Files surface's own remediation — the
        # one field that legitimately differs, because it names where the operator re-reads.
        raise _attempt_cas_409(node_id, expected_attempt, current_attempt, message,
                               remediation="Reload Files and request the current node attempt.")

    @router.get("/api/runs/{run_id}/artifacts")
    def artifacts(run_id: str, expected_generation: str = Query(...),
                  node_id: Optional[int] = Query(default=None, ge=0),
                  root: Optional[str] = Query(default=None, max_length=300),
                  offset: int = Query(default=0, ge=0),
                  limit: Optional[int] = Query(default=None, ge=1, le=5_000)):
        """List files currently visible to the run, grouped by root.

        The run directory and declared RepoTask host paths are live request-time views. They can contain
        inputs, later edits and outputs, so this endpoint explicitly reports workspace visibility rather
        than claiming file-level production provenance it cannot prove. The response is fenced to the
        required run generation; files in a current node workdir carry their node id and attempt.

Historical incident details omitted."""
        rd = _run_dir(run_id)
        generation = _assert_artifact_generation(rd, expected_generation, phase="before")
        before_state = srv.state(rd)
        try:
            exposed = _artifact_exposure_policy(rd)
        except ArtifactPolicyUnavailable:
            # A 503 is deliberate: a failed security proof is unavailable, not a truthful empty list.
            raise HTTPException(503, "artifact inventory unavailable") from None
        out = []
        node_attempts: dict[int, int] = {}

        def _identify_node_file(candidate: Path, file_info: dict) -> Optional[dict]:
            node_id = _artifact_node_id(rd, candidate)
            if node_id is None:
                return file_info
            attempt = _node_attempt(before_state, node_id)
            # A leftover/crash-era node directory without folded ownership has no trustworthy
            # attempt identity. Drop it before it can consume a bounded inventory slot.
            if attempt is None:
                return None
            node_attempts[node_id] = attempt
            return {**file_info, "node_id": node_id, "attempt": attempt}

        roots = _artifact_roots(rd)
        if node_id is not None:
            root = "run"
        if root is not None:
            roots = [r for r in roots if r["id"] == root]
            if not roots:
                raise HTTPException(404, "no such artifact root")
        for r in roots:
            start = None
            if node_id is not None:
                # One experiment's workdir, addressed exactly as the run root addresses it.
                start = r["base"] / "nodes" / f"node_{node_id}"
                if start.is_symlink() or not start.is_dir():
                    start = None
            if node_id is not None and start is None:
                files, truncated = [], False
            else:
                files, truncated = _list_artifact_files(
                    r["base"], exposed=exposed, transform=_identify_node_file, start=start,
                    offset=offset, limit=limit)
            visibility = "run_workspace" if r["id"] == "run" else "live_task_path"
            out.append({"id": r["id"], "label": r["label"], "path": str(r["base"]),
                        "is_run_dir": r["id"] == "run", "truncated": truncated,
                        "visibility": visibility, "n_files": len(files), "files": files,
                        "offset": offset,
                        "next_offset": offset + len(files) if truncated else None,
                        **({"node_id": node_id} if node_id is not None else {})})
        generation = _assert_artifact_generation(rd, expected_generation, phase="while")
        after_state = srv.state(rd)
        for node_id, expected_attempt in node_attempts.items():
            current_attempt = _node_attempt(after_state, node_id)
            if current_attempt != expected_attempt:
                _artifact_attempt_conflict(
                    node_id, expected_attempt, current_attempt,
                    "The node was reset while its file inventory was being prepared.")
        generation = _assert_artifact_generation(rd, expected_generation, phase="while")
        return {
            "run_id": run_id,
            "run_generation": generation,
            "inventory_semantics": "live_workspace_snapshot",
            "roots": out,
        }

    def _read_artifact_fenced(run_id: str, root: str, path: str, expected_generation: str,
                              node_id: Optional[int], attempt: Optional[int], reader):
        """The ONE fenced read behind `/artifact`, `/artifact/raw` and `/artifact/meta`.

        Root lookup, traversal guard, node-attempt fence, exposure policy and the opened-descriptor
        identity checks, then `reader(fileobj, size)` runs ON THE VERIFIED DESCRIPTOR and its result
        is returned after the generation/attempt are re-checked: `(payload, size, identity)`. A new
        view of an artifact is a new `reader`, never a second copy of these fences."""
        rd = _run_dir(run_id)
        generation = _assert_artifact_generation(rd, expected_generation, phase="before")
        base = next((r["base"] for r in _artifact_roots(rd) if r["id"] == root), None)
        if base is None:
            raise HTTPException(404, "no such artifact root")
        candidate = base / path
        try:
            target = candidate.resolve(strict=True)
            target_stat = target.stat()
        except (OSError, RuntimeError, ValueError):
            raise HTTPException(404, "no such artifact") from None
        if target != base and base not in target.parents:     # path-traversal guard
            raise HTTPException(404, "no such artifact")
        target_node_id = _artifact_node_id(rd, target)
        target_attempt = None
        if target_node_id is not None:
            if node_id is None or attempt is None:
                raise HTTPException(400, {
                    "code": "node_attempt_required",
                    "node_id": target_node_id,
                    "message": "Node workspace files require their exact node id and attempt.",
                    "remediation": "Reload Files and echo the node_id and attempt from its inventory entry.",
                })
            target_attempt = _node_attempt(srv.state(rd), target_node_id)
            if node_id != target_node_id:
                # The one refusal in this family that names TWO identities, so it carries the extra
                # node_id pair through the same builder rather than restating the common four keys.
                raise _attempt_cas_409(
                    target_node_id, attempt, target_attempt,
                    "The requested file now belongs to a different node identity.",
                    remediation="Reload Files and request the current node and attempt.",
                    expected_node_id=node_id, current_node_id=target_node_id)
            if target_attempt is None or attempt != target_attempt:
                _artifact_attempt_conflict(
                    target_node_id, attempt, target_attempt,
                    "The node attempt changed before its file was read.")
        try:
            exposed = _artifact_exposure_policy(rd)
        except ArtifactPolicyUnavailable:
            raise HTTPException(503, "artifact access unavailable") from None
        expected_identity = _artifact_file_identity(target_stat)
        if expected_identity is None:
            raise HTTPException(503, "artifact access unavailable")
        if not exposed(candidate, path, target_stat):
            raise HTTPException(404, "no such artifact")
        try:
            with open(target, "rb") as f:
                opened_stat = os.fstat(f.fileno())
                opened_identity = _artifact_file_identity(opened_stat)
                if opened_identity is None:
                    raise HTTPException(503, "artifact access unavailable")
                if opened_identity != expected_identity:
                    raise HTTPException(404, "no such artifact")
                current_target = candidate.resolve(strict=True)
                if current_target != base and base not in current_target.parents:
                    raise HTTPException(404, "no such artifact")
                current_identity = _artifact_file_identity(current_target.stat())
                if current_identity is None:
                    raise HTTPException(503, "artifact access unavailable")
                if current_identity != opened_identity:
                    raise HTTPException(404, "no such artifact")
                # authorize the opened descriptor as well as the path; writable roots can
                # otherwise swap a safe pathname to a protected trace hardlink before open. Refresh
                # protected identities too in case the run-root source was replaced during the race.
                opened_exposed = _artifact_exposure_policy(rd)
                if not opened_exposed(current_target, path, opened_stat):
                    raise HTTPException(404, "no such artifact")
                size = opened_stat.st_size
                payload = reader(f, size)
        except ArtifactPolicyUnavailable:
            raise HTTPException(503, "artifact access unavailable") from None
        except (OSError, RuntimeError, ValueError):
            raise HTTPException(404, "no such artifact") from None
        generation = _assert_artifact_generation(rd, expected_generation, phase="while")
        if target_node_id is not None:
            current_attempt = _node_attempt(srv.state(rd), target_node_id)
            if current_attempt != target_attempt:
                _artifact_attempt_conflict(
                    target_node_id, target_attempt, current_attempt,
                    "The node was reset while its file was being read.")
        generation = _assert_artifact_generation(rd, expected_generation, phase="while")
        response_identity = {"run_generation": generation}
        if target_node_id is not None:
            response_identity.update({"node_id": target_node_id, "attempt": target_attempt})
        return payload, size, response_identity

    @router.get("/api/runs/{run_id}/readiness-bindings")
    def get_readiness_bindings(run_id: str, response: Response,
                               expected_generation: str = Query(..., pattern=r"^[0-9a-f]{64}$")):
        """Read late-binding receipts and current scope/attempt status, without granting authority."""
        from looplab.harness.readiness_binding import snapshot
        response.headers["Cache-Control"] = "no-store"
        return snapshot(_run_dir(run_id), expected_generation)

    @router.post("/api/runs/{run_id}/readiness-bindings")
    def post_readiness_binding(run_id: str, body: ReadinessBindingRequest):
        """Bind a terminal producer manifest to unchanged scientific scope; grants no execution."""
        from looplab.harness.readiness_binding import publish
        rd = _run_dir(run_id)
        def read_manifest(path, node_id, attempt):
            def digest_file(handle, size):
                if size > 1024 * 1024:
                    raise HTTPException(413, "manifest exceeds 1 MiB")
                return hashlib.sha256(handle.read()).hexdigest()
            digest, _, identity = _read_artifact_fenced(run_id, "run", path, body.expected_generation,
                                                         node_id, attempt, digest_file)
            return digest, identity
        def read_artifact(path, node_id, attempt):
            def digest_file(handle, size):
                if size > 16 * 1024 * 1024 * 1024:
                    raise HTTPException(413, "artifact exceeds 16 GiB verification limit")
                before = os.fstat(handle.fileno())
                digest = hashlib.sha256()
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                after = os.fstat(handle.fileno())
                from looplab.core.atomicio import file_identity
                if file_identity(before) != file_identity(after):
                    raise HTTPException(409, "artifact changed during verification")
                return digest.hexdigest()
            digest, _, identity = _read_artifact_fenced(run_id, "run", path, body.expected_generation,
                                                         node_id, attempt, digest_file)
            return digest, identity
        return publish(srv, rd, body, read_manifest, read_artifact)

    @router.get("/api/runs/{run_id}/artifact")
    def artifact(run_id: str, root: str, path: str,
                 expected_generation: str = Query(...),
                 node_id: Optional[int] = Query(default=None, ge=0),
                 attempt: Optional[int] = Query(default=None, ge=0)):
        """Serve ONE artifact's content for inline viewing. `root` must be one of the ids returned by
        /artifacts; `path` is resolved within that root and traversal-guarded (a browser can never read
        outside the declared roots). Text is returned UTF-8 (errors replaced) capped at 2 MB; binary or
        oversize files return is_text=false / truncated=true with no inline content. The exact inventory
        generation is required; a canonical node-workdir target additionally requires node id + attempt."""
        head, size, response_identity = _read_artifact_fenced(
            run_id, root, path, expected_generation, node_id, attempt,
            lambda f, _size: f.read(_ART_MAX_BYTES + 1))
        body = head[:_ART_MAX_BYTES]
        if b"\x00" in body:                                    # a NUL anywhere in the read → binary
            return {"root": root, "path": path, "size": size, "is_text": False,
                    "truncated": False, "content": None, **response_identity}
        return {"root": root, "path": path, "size": size, "is_text": True,
                "truncated": size > _ART_MAX_BYTES,
                "content": body.decode("utf-8", errors="replace"), **response_identity}

    # The two preview views (doc 77 §3) read through `_read_artifact_fenced` — the SAME root, traversal,
    # node-attempt, exposure-policy and descriptor-identity fences as `/artifact` — and differ only in
    # what they do with the verified descriptor (`serve/artifacts.py` states what each may read).
    _RAW_HEADERS = {"X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": "sandbox; default-src 'none'",
                    "Cache-Control": "no-store", "Content-Disposition": "inline"}

    @router.get("/api/runs/{run_id}/artifact/raw")
    def artifact_raw(run_id: str, root: str, path: str,
                     expected_generation: str = Query(...),
                     node_id: Optional[int] = Query(default=None, ge=0),
                     attempt: Optional[int] = Query(default=None, ge=0)):
        """Serve ONE raster image (PNG/JPEG/GIF/WebP) or PDF for inline preview. The suffix AND the
        magic number must name the same format; anything else (SVG, HTML, a mislabelled body) is a
        415 `preview_unsupported`, and an image over 16 MiB a 413 `preview_too_large`. Served with
        `nosniff` and a sandboxing CSP, fenced exactly like `/artifact`."""
        def read(f, size):
            if size > ART_RAW_MAX_BYTES:
                raise HTTPException(413, {"code": "preview_too_large", "size": size,
                                          "limit": ART_RAW_MAX_BYTES,
                                          "message": "Image is too large to preview inline."})
            body = f.read(ART_RAW_MAX_BYTES + 1)
            mime = preview_mime(path, body[:64])
            if mime is None:
                raise HTTPException(415, {"code": "preview_unsupported",
                                          "message": "Only PNG, JPEG, GIF and WebP images and PDF "
                                                     "documents whose content matches their "
                                                     "extension are previewed."})
            return body, mime

        (body, mime), _size, identity = _read_artifact_fenced(
            run_id, root, path, expected_generation, node_id, attempt, read)
        headers = dict(_RAW_HEADERS, **{"X-LoopLab-Run-Generation": str(identity["run_generation"])})
        return Response(content=body, media_type=mime, headers=headers)

    @router.get("/api/runs/{run_id}/artifact/meta")
    def artifact_metadata(run_id: str, root: str, path: str,
                          expected_generation: str = Query(...),
                          node_id: Optional[int] = Query(default=None, ge=0),
                          attempt: Optional[int] = Query(default=None, ge=0)):
        """Describe ONE artifact without interpreting it as code: size, sha256 (skipped over 512 MiB),
        the magic-number kind, and the safetensors header / zip member list / `.npy` header when the
        file is one. Nothing is unpickled or executed. Fenced exactly like `/artifact`."""
        meta, _size, identity = _read_artifact_fenced(
            run_id, root, path, expected_generation, node_id, attempt,
            lambda f, size: artifact_meta(f, size, path))
        return {"root": root, "path": path, **meta, **identity}

    # Historical incident details omitted.

    @router.post("/api/runs/{run_id}/report-figures")
    def report_figure_upload(run_id: str, body: ReportFigureUpload):
        """Copy ONE raster image artifact into the run's report-figure store and return its id
        (`{figure_id, mime, bytes, source}`) for `report_generated.content.figures`. The read is
        fenced exactly like `/artifact/raw`; PNG/JPEG/GIF/WebP only, suffix and magic agreeing."""
        from looplab.serve.report_figures import FIGURE_MAX_BYTES, store_figure

        if any(v is not None and v < 0 for v in (body.node_id, body.attempt)):
            raise HTTPException(400, "node_id and attempt must be non-negative")

        def read(f, size):
            if size > min(ART_RAW_MAX_BYTES, FIGURE_MAX_BYTES):
                raise HTTPException(413, {"code": "figure_too_large", "size": size,
                                          "limit": min(ART_RAW_MAX_BYTES, FIGURE_MAX_BYTES)})
            data = f.read(FIGURE_MAX_BYTES + 1)
            mime = raster_mime(body.path, data[:64])
            if mime is None:
                raise HTTPException(415, {"code": "figure_unsupported",
                                          "message": "A report figure must be a PNG, JPEG, GIF or "
                                                     "WebP image whose content matches its extension."})
            return data, mime

        (data, mime), size, identity = _read_artifact_fenced(
            run_id, body.root, body.path, body.expected_generation, body.node_id, body.attempt, read)
        try:
            figure_id = store_figure(_run_dir(run_id), data, mime)
        except (OSError, ValueError) as exc:
            raise HTTPException(503, {"code": "figure_storage_unavailable",
                                      "message": "The figure could not be stored."}) from exc
        source = {"root": body.root, "path": body.path,
                  **({"node_id": identity["node_id"], "attempt": identity["attempt"]}
                     if "node_id" in identity else {})}
        return {"figure_id": figure_id, "mime": mime, "bytes": size, "source": source,
                "run_generation": identity["run_generation"],
                "use": {"figure_id": figure_id, "caption": body.caption[:300]}}

    @router.get("/api/runs/{run_id}/report-figures/{figure_id}")
    def report_figure(run_id: str, figure_id: str):
        """Serve one stored report figure (re-verified against its own sha256)."""
        from looplab.serve.report_figures import read_figure, valid_figure_id
        if not valid_figure_id(figure_id):
            raise HTTPException(404, "no such figure")
        found = read_figure(_run_dir(run_id), figure_id)
        if found is None:
            raise HTTPException(404, "no such figure")
        data, mime = found
        return Response(content=data, media_type=mime, headers=dict(_RAW_HEADERS))

    @router.get("/api/runs/{run_id}/report/versions")
    def report_versions_route(run_id: str, response: Response):
        """Every `report_generated` row, newest first: seq, when, who published it, its content
        digest and `duplicate_of` when it repeats an earlier version (`serve/report_history.py`)."""
        from looplab.serve.report_history import report_versions
        response.headers["Cache-Control"] = "no-store"
        rd = _run_dir(run_id)
        state = srv.state(rd)
        current = (state.report or {}).get("published_seq") if isinstance(state.report, dict) else None
        return {"run_id": run_id, **report_versions(srv.events(rd), current_seq=current)}

    @router.get("/api/runs/{run_id}/report/versions/{seq}")
    def report_version_route(run_id: str, seq: int, response: Response):
        """The sanitized content of the report published at `seq` (the fold's own sanitizer)."""
        from looplab.serve.report_history import report_digest, report_version
        response.headers["Cache-Control"] = "no-store"
        if seq < 0:
            raise HTTPException(404, "no such report version")
        rd = _run_dir(run_id)
        events = srv.events(rd)
        content = report_version(events, seq)
        if content is None:
            raise HTTPException(404, "no such report version")
        result = {"run_id": run_id, "seq": seq, "digest": report_digest(content), "content": content}
        from looplab.serve.report_summary import has_run_summary, report_display, run_summary
        if has_run_summary(content):
            from looplab.events.replay import fold
            state = fold(events)
            complete = srv.log_integrity(rd)["complete"]
            result.update(display_content=report_display(content),
                          report_summary=run_summary(events, state, content, run_id, source_complete=complete),
                          run_generation=run_generation_token(events))
            if content.get("campaign_overview"):
                result["campaign_overview_summary"] = run_summary(
                    events, state, content, run_id, overview=True, source_complete=complete)
        return result

    @router.get("/api/runs/{run_id}/trace")
    def trace(run_id: str,
              expected_generation: Optional[str] = Query(default=None)):
        rd = _run_dir(run_id)
        before_generation = _begin_trace_read(rd, expected_generation)
        try:
            # light=True: strip prompt/output text — the run-level timeline needs only structure +
            # timing + token usage; a heavy run's recorded I/O can be ~50 MB and crash the browser. Served
            # via the light span index + a file-identity cache (`srv.trace_view`): reads ~20 MB of
            # structure, not the whole (up to 1 GB) spans.jsonl, so the first click is ~1 s not ~15 s.
            payload = srv.trace_view(rd)
        except Exception:  # noqa: BLE001 — a malformed/foreign spans.jsonl must degrade, not 500
            payload = _trace_unavailable(
                run_id=run_id, task_id="", nodes={}, rollups={}, unscoped=[], summary={})
        generation = _finish_trace_read(rd, before_generation, expected_generation)
        return _trace_response({**payload, "run_generation": generation or None})

    @router.get("/api/runs/{run_id}/cards/{card_id}/trace")
    def card_trace(run_id: str, card_id: str,
                   expected_generation: Optional[str] = Query(default=None)):
        """One CARD's whole story: the research that proposed it, then every node it produced.

        A Card is one hypothesis; the Researcher proposes it and the Developer builds one or more
        nodes under it. Those two halves lived on different screens because no join existed between
        them — see `node_build.stamp_proposal_span`. This is the surface that join was for.

        Sections are LIGHT rows naming their traces, not trees: the reader opens the one they want
        through `/trace/by_trace/{trace_id}` for a proposal and `/nodes/{n}/trace` for a node, both of
        which already bound their own I/O. A card whose research cannot be matched returns an empty
        `research` list rather than a guessed one — a mis-attributed hypothesis is worse than none.
        """
        rd = _run_dir(run_id)
        # `_begin_trace_read` OPENS with `_assert_trace_reset_clear`, so a second call here was a
        # duplicated absent-fence probe — measured at 105-950 ms each on the geesefs/S3 mount a run
        # root usually lives on (CLAUDE.md records five such probes costing a 1,714 ms median before
        # `_warm_directory_lookup`). The three sibling trace routes do not pre-call it either.
        before_generation = _begin_trace_read(rd, expected_generation)
        try:
            payload = srv.card_trace_view(rd, card_id)
        except Exception:  # noqa: BLE001 — a malformed/foreign spans.jsonl must degrade, not 500
            payload = _trace_unavailable(card_id=card_id, research=[], nodes=[])
        generation = _finish_trace_read(rd, before_generation, expected_generation)
        return {**payload, "run_id": run_id, "run_generation": generation or None}

    @router.get("/api/runs/{run_id}/trace/by_trace/{trace_id}")
    def trace_by_trace(run_id: str, trace_id: str,
                       limit: int = Query(default=0, ge=0),
                       expected_generation: Optional[str] = Query(default=None)):
        """Spans of ONE operation's trace (by trace_id) as a tree, WITH capped I/O — powers the
        per-event trace expansion: a strategy_decision / hypothesis_merged event carries its own
        operation's trace_id (the engine wraps each op in a named new_trace span and appends the event
        inside, so eventstore stamps it), and the UI shows only THAT trace here, not the node's whole
        Researcher+Developer trace.

Historical incident details omitted."""
        rd = _run_dir(run_id)
        before_generation = _begin_trace_read(rd, expected_generation)
        from looplab.events.traceview import (
            TRACE_DETAIL_SPAN_CAP, _bounded_tail, _cap_span_io, _normalized_id,
            _projection_counter, _response_projection, _tree, hydrate_inputs, load_spans,
            settle_node_span_cap)
        span_cap = settle_node_span_cap(limit, default=TRACE_DETAIL_SPAN_CAP)
        try:
            # Read only this trace's spans (by byte offset via the index), not the whole spans.jsonl.
            from looplab.events.span_index import get_index
            idx = get_index(rd / "spans.jsonl")
            safe_tid = _normalized_id(trace_id)
            if safe_tid is None:
                raise ValueError("invalid trace id")
            total = idx.trace_span_count(safe_tid) if idx is not None else None
            if idx is not None:
                raw = idx.full_spans_for_trace(safe_tid, span_cap)
            else:
                raw, total = _bounded_tail(
                    (s for s in load_spans(rd / "spans.jsonl")
                     if s.get("trace_id") == safe_tid), span_cap)
            # Reconstruct the retained delta-encoded input before applying browser caps, so the per-op
            # tree does not mistake a delta for a complete diagnostic projection.
            # Both `raw` branches above are already normalized (SpanIndex._read_full / load_spans).
            spans = [_cap_span_io(s) for s in hydrate_inputs(raw, _normalized=True)]
            total = max(len(spans), _projection_counter(total) if total is not None else len(raw))
            projection = _response_projection(
                total_spans=total, visible_spans=len(spans),
                truncated_spans=sum(1 for span in spans
                                    if (span.get("_projection") or {}).get("truncated") is True))
            payload = {"schema": TRACE_PROJECTION_SCHEMA,
                    "spans": _tree(spans, _normalized=True),
                    "count": total, "visible_count": len(spans),
                    "omitted_count": projection["omitted_spans"], "projection": projection}
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001 — malformed spans must degrade, not 500
            payload = _trace_unavailable(spans=[])
        generation = _finish_trace_read(rd, before_generation, expected_generation)
        # Echo the SUBJECT. Every trace surface fences a late response from the previous subject
        # before rendering it (`ui/src/traceSurfaceModel.js::traceSubjectMatches`); the node routes
        # have echoed `node_id`/`attempt` for exactly that all along, and this one answered with no
        # identity at all — so the one surface that now renders both had nothing to fence on here.
        return _trace_response({**payload, "trace_id": str(trace_id),
                                "run_generation": generation or None})

    @router.get("/api/runs/{run_id}/trace/by_trace/{trace_id}/conversation")
    def trace_by_trace_conversation(run_id: str, trace_id: str,
                                    limit: int = Query(default=0, ge=0),
                                    expected_generation: Optional[str] = Query(default=None)):
        """ONE operation's trace as the LINEAR conversation, the twin of `/nodes/{nid}/conversation`.

Historical incident details omitted.

        No ETag here, deliberately. The node twin's conditional machinery is keyed on the node
        window snapshot (`SpanIndex.node_window_snapshot`) and exists because that surface polls
        every 4 s while a node is being worked; a closed operation's trace is immutable and is read
        once, so the cheap `no-store` contract is the honest one rather than a second cache key that
        would need its own invalidation proof."""
        rd = _run_dir(run_id)
        before_generation = _begin_trace_read(rd, expected_generation)
        from looplab.events.traceview import (
            TRACE_CONVERSATION_SPAN_CAP, _normalized_id, build_trace_conversation, hydrate_inputs,
            load_spans, settle_node_span_cap)
        span_cap = settle_node_span_cap(limit, default=TRACE_CONVERSATION_SPAN_CAP)
        try:
            from looplab.events.span_index import get_index
            idx = get_index(rd / "spans.jsonl")
            safe_tid = _normalized_id(trace_id)
            if safe_tid is None:
                raise ValueError("invalid trace id")
            total = idx.trace_span_count(safe_tid) if idx is not None else None
            raw = (idx.full_spans_for_trace(safe_tid, span_cap) if idx is not None
                   else load_spans(rd / "spans.jsonl"))
            # Same delta reconstruction the span-tree twin does: a retained delta is not a complete
            # observation, and the conversation reads those inputs.
            payload = build_trace_conversation(
                srv.trace_scalars(rd), hydrate_inputs(raw, _normalized=True), safe_tid,
                total_spans=total, span_cap=span_cap,
                # Both branches above return normalized projections, never raw durable dictionaries.
                _normalized=True)
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001 — malformed spans must degrade, not 500
            payload = _trace_unavailable(trace_id=str(trace_id), stages=[])
        generation = _finish_trace_read(rd, before_generation, expected_generation)
        return _trace_response({**payload, "trace_id": str(trace_id),
                                "run_generation": generation or None})

    # The two agents a provenance graph has to be able to tell apart, and the roles that say WHICH
    # of them did what.  Until 2026-08-19 there was only the software one, and every activity was
    # associated with it unconditionally — so a node whose idea an OPERATOR wrote by branching from a
    # snapshot (`Node.forked_from`) was exported as the engine's own proposal, with the parent's
    # inherited `ll:rationale` sitting on it as if the Researcher had written it for this experiment.
    # That is the exact misreading `forked_from` exists to prevent, in the one surface whose entire
    # job is provenance.  Roles are attached only where there are two agents to distinguish, so an
    # ordinary node's association is byte-identical to what it always was.
    _PROV_OPERATOR_AGENT = "agent:operator"
    _PROV_ROLE_IDEA = "ll:idea-author"
    _PROV_ROLE_IMPLEMENTER = "ll:implementer"

    def _fork_attribution(n) -> Optional[dict]:
        """Split a branched node's idea into what the OPERATOR authored and what the PARENT gave it.

        Reads only the stamped receipt (`serve/control_validation.py::_normalize_fork_receipt`) plus
        the node's own idea, and refuses to guess past either:

          * `authored_fields` / `not_carried_fields` are the server's split of the diff and are what
            "the operator changed" means.  A receipt written before they existed carries neither, and
            this returns `ll:attribution: "legacy"` with the raw `changed_fields` and NO split rather
            than re-deriving one the parent's idea is needed for (and the parent may since have been
            reset out of the folded state).
          * `carried_over` — the fields the parent DID contribute — is the one part a reader can
            derive soundly: an idea field this node substantively carries that the receipt does not
            list as different from its base is, by construction, the base's own value.  It is the
            complement of `changed_fields`, not of `authored_fields`, so a field the branch left
            behind never reads as inherited.
        """
        receipt = n.forked_from
        if not isinstance(receipt, dict):
            return None
        changed = receipt.get("changed_fields")
        if not isinstance(changed, list) or not all(isinstance(f, str) for f in changed):
            # A hand-authored or corrupt receipt proves the branch happened and nothing else. Say the
            # lineage, claim no attribution — an empty split would read as "the operator changed
            # nothing", which is a stronger statement than "it was not recorded".
            return {"ll:attribution": "unrecorded"}
        carried_over = sorted(
            field for field in Idea.model_fields
            if field not in changed and idea_field_carried(getattr(n.idea, field, None)))
        authored = receipt.get("authored_fields")
        not_carried = receipt.get("not_carried_fields")
        out = {"ll:changed_fields": list(changed), "ll:carried_over_fields": carried_over}
        if isinstance(authored, list) and isinstance(not_carried, list):
            out["ll:attribution"] = "stamped"
            out["ll:authored_fields"] = list(authored)
            out["ll:not_carried_fields"] = list(not_carried)
        else:
            out["ll:attribution"] = "legacy"
        return out

    # ------------------------------------------------------------------ the CLAIMS half (row 30)
    # The export said what the SEARCH did — solutions, experiments, lineage — and nothing about what
    # the run CLAIMED, although `research_completed` already holds each memo's claims, the exact-span
    # evidence ids they are BOUND to (`core/research_record.py::bind_claims_to_evidence`) and the
    # decoupled verifier's verdict on each (D8). A provenance graph without them can answer "which
    # change improved metric M" and not "what did this run conclude, and on what evidence" — which is
    # the question a reviewer asks, and the shape the field's PROV-O profile settled on: claims as
    # INDIVIDUALS, derived from the evidence and the experiments they cite, generated by the pass
    # that made them.
    #
    # Every value here is already sanitized: the fold stores the memo through
    # `sanitize_research_memo_payload` (redaction, control stripping, caps), so this projection only
    # bounds LENGTH and COUNT. It invents nothing: a cited node that is no longer in the folded state
    # is named as missing rather than given a made-up solution entity, and a claim whose verdict
    # cannot be bound to it carries the binding's own failure instead of a neighbour's verdict.
    _PROV_ROLE_RESEARCHER = "ll:researcher"
    _PROV_CLAIM_CAP = 400          # claims exported, oldest memo first; the rest are counted, not cut
    _PROV_TEXT_CAP = 400

    def _prov_text(value) -> str:
        return str(value or "")[:_PROV_TEXT_CAP]

    def _claim_verdict(claim: dict, verdicts, index: int) -> tuple[Optional[dict], str]:
        """`(the verdict row for this claim, how it was bound)`.

        Verdicts are positional (`trust/memo_verify.py` returns one per claim, in order) and each
        carries its own `statement`, so alignment is CHECKABLE rather than assumed: a memo whose
        claim list was capped after the verdicts were computed would otherwise export claim *i*'s
        text under claim *j*'s verdict. Index first, then a unique statement match, then nothing —
        an unbound verdict is reported as unbound, never guessed.
        """
        if not isinstance(verdicts, list) or not verdicts:
            return None, "not_verified"
        statement = claim.get("statement")
        row = verdicts[index] if index < len(verdicts) else None
        if isinstance(row, dict) and row.get("statement") == statement:
            return row, "aligned"
        same = [r for r in verdicts
                if isinstance(r, dict) and r.get("statement") == statement]
        if len(same) == 1:
            return same[0], "statement"
        return None, "unmatched"

    def _research_provenance(st, agent, ent, act, wgb, waw, wdf) -> dict:
        """Add one activity per deep-research memo and one entity per claim; return what was cut."""
        exported = 0
        omitted_claims = 0
        omitted_memos = 0
        for index, memo in enumerate(st.research):
            if not isinstance(memo, dict):
                continue
            claims = [c for c in (memo.get("claims") or ()) if isinstance(c, dict)]
            if exported >= _PROV_CLAIM_CAP:
                omitted_memos += 1
                omitted_claims += len(claims)
                continue
            memo_id = memo.get("memo_id")
            key = memo_id if isinstance(memo_id, str) and memo_id else f"idx{index}"
            activity = f"memo:{key}"
            verification = memo.get("verification")
            verification = verification if isinstance(verification, dict) else {}
            act[activity] = {
                "prov:label": f"deep-research pass · memo {key}",
                "ll:at_node": memo.get("at_node"),
                "ll:trigger": _prov_text(memo.get("trigger")),
                "ll:summary": _prov_text(memo.get("summary")),
                "ll:claims": len(claims),
                "ll:verification_method": _prov_text(verification.get("method")) or "none",
                "ll:unsupported_claims": verification.get("unsupported"),
            }
            waw[f"waw:{activity}"] = {"prov:activity": activity, "prov:agent": agent,
                                      "prov:role": _PROV_ROLE_RESEARCHER}
            verdicts = verification.get("verdicts")
            for position, claim in enumerate(claims):
                if exported >= _PROV_CLAIM_CAP:
                    omitted_claims += len(claims) - position
                    break
                exported += 1
                claim_id = claim.get("claim_id")
                cid = ("claim:" + claim_id) if isinstance(claim_id, str) and claim_id \
                    else f"claim:{key}:{position}"
                verdict_row, binding = _claim_verdict(claim, verdicts, position)
                cited = [n for n in (claim.get("node_ids") or ()) if isinstance(n, int)]
                present = [n for n in cited if n in st.nodes]
                evidence_ids = [e for e in (claim.get("evidence_ids") or ()) if isinstance(e, str)]
                ent[cid] = {
                    "prov:label": f"claim {position + 1} of memo {key}",
                    "prov:type": "ll:Claim",
                    "ll:statement": _prov_text(claim.get("statement")),
                    "ll:memo": key,
                    "ll:cited_nodes": cited,
                    # A claim citing an experiment the fold no longer holds (reset, tombstoned, or a
                    # model-invented id) keeps the citation and names the gap. Inventing the entity
                    # would make an unresolvable reference look like lineage.
                    "ll:cited_missing_nodes": [n for n in cited if n not in st.nodes],
                    "ll:cited_urls": [_prov_text(u) for u in (claim.get("urls") or ())],
                    "ll:evidence_ids": evidence_ids,
                    "ll:verdict_binding": binding,
                }
                if isinstance(verdict_row, dict):
                    ent[cid]["ll:verdict"] = _prov_text(verdict_row.get("verdict"))
                    ent[cid]["ll:verdict_note"] = _prov_text(verdict_row.get("note"))
                    evidence = verdict_row.get("evidence")
                    if isinstance(evidence, dict):
                        # `complete` is the verifier's own statement about the evidence set it saw
                        # (`trust/memo_verify.py`): an incomplete or stale set is why a `supported`
                        # verdict is withheld, so a reader of the graph must see it beside the verdict.
                        ent[cid]["ll:evidence_complete"] = evidence.get("complete")
                wgb[f"wgb:{cid}"] = {"prov:entity": cid, "prov:activity": activity}
                for node_id in present:
                    node = st.nodes[node_id]
                    solution = f"sol:{node_id}:{node.attempt}"
                    wdf.append({"prov:generatedEntity": cid, "prov:usedEntity": solution})
                for evidence_id in evidence_ids:
                    item = st.research_evidence.get(evidence_id)
                    entity = f"evidence:{evidence_id}"
                    if isinstance(item, dict):
                        ent.setdefault(entity, {
                            "prov:label": f"evidence {evidence_id}",
                            "prov:type": "ll:Evidence",
                            "ll:kind": _prov_text(item.get("kind")),
                            "ll:tool": _prov_text(item.get("tool")),
                            "ll:locator": _prov_text(item.get("locator")),
                            "ll:quote": _prov_text(item.get("quote")),
                            "ll:bytes": item.get("bytes"),
                            "ll:turn": item.get("turn"),
                        })
                    else:
                        # The binding survives its evidence: a memo folded before the ledger existed
                        # (or one whose item was dropped by a cap) still names the id it was bound to.
                        ent.setdefault(entity, {"prov:label": f"evidence {evidence_id}",
                                                "prov:type": "ll:Evidence",
                                                "ll:lifecycle": "unrecorded"})
                    wdf.append({"prov:generatedEntity": cid, "prov:usedEntity": entity})
        return {"claims": omitted_claims, "memos": omitted_memos} if omitted_claims else {}

    @router.get("/api/runs/{run_id}/prov")
    def prov(run_id: str):
        """W3C-PROV-style provenance of the search DAG AND of what the run claimed: each node's
        solution is an entity generated by an experiment activity (its operator), derived from its
        parent nodes; each deep-research claim is an entity generated by that memo's pass, derived
        from the experiments it cites and the exact evidence spans it is bound to, carrying the
        verifier's verdict. Lets both be queried as one knowledge graph ('which change improved
        metric M the most', 'what does this run claim, and on what evidence').

        An OPERATOR-BRANCHED node (`Node.forked_from`) is attributed to a second agent, because its
        idea is part operator-authored and part inherited and a reader must be able to tell which.
        """
        st = srv.state(_run_dir(run_id))
        agent = f"agent:looplab/{st.config_hash or 'run'}"
        ent, act, wgb, used, wdf, waw = {}, {}, {}, {}, [], {}
        agents = {agent: {"prov:type": "prov:SoftwareAgent"}}
        for n in st.nodes.values():
            generation = n.attempt
            e, a = f"sol:{n.id}:{generation}", f"exp:{n.id}:{generation}"
            ent[e] = {"prov:label": f"solution node {n.id} · generation {generation}",
                      "ll:node_id": n.id, "ll:generation": generation,
                      "ll:metric": n.robust_metric,
                      # Under an operator retarget (doc 68 68.2) `ll:metric` is a declared extra
                      # metric's: the entity names it and carries the task's own number beside it
                      # (critic 2026-09-27). Absent on every other run, whose document is unchanged.
                      **({"ll:objective_key": st.objective_key, "ll:task_metric": n.task_metric}
                         if st.objective_key else {}),
                      "ll:status": n.status, "ll:operator": n.operator, "ll:feasible": n.feasible,
                      "ll:is_best": n.id == st.best_node_id}
            act[a] = {"prov:label": f"{n.operator} experiment · node {n.id} · generation {generation}",
                      "ll:node_id": n.id, "ll:generation": generation,
                      "ll:params": n.idea.params,
                      "ll:rationale": n.idea.rationale}
            wgb[f"wgb:{n.id}:{generation}"] = {"prov:entity": e, "prov:activity": a}
            waw[f"waw:{n.id}:{generation}"] = {"prov:activity": a, "prov:agent": agent}
            attribution = _fork_attribution(n)
            if attribution is not None:
                receipt = n.forked_from
                # The idea was authored by a person. Say so on the ACTIVITY (the authoring act), keep
                # the software agent on it as the IMPLEMENTER — the Developer really did write this
                # node's code — and give both associations a role, so neither reads as the whole
                # story. The vantage point travels too: `observed_seq` is the projection of the run
                # the operator was reading when they formed the branch.
                agents.setdefault(_PROV_OPERATOR_AGENT,
                                  {"prov:type": "prov:Person", "prov:label": "run operator"})
                waw[f"waw:{n.id}:{generation}"]["prov:role"] = _PROV_ROLE_IMPLEMENTER
                waw[f"waw:{n.id}:{generation}:operator"] = {
                    "prov:activity": a, "prov:agent": _PROV_OPERATOR_AGENT,
                    "prov:role": _PROV_ROLE_IDEA}
                act[a].update(attribution)
                act[a]["ll:idea_author"] = "operator"
                act[a]["ll:branched_from_node"] = receipt.get("node_id")
                act[a]["ll:branched_from_generation"] = receipt.get("generation")
                act[a]["ll:observed_seq"] = receipt.get("observed_seq")
                act[a]["ll:base_idea_digest"] = receipt.get("base_idea_digest")
            for p in n.parent_ids:
                parent_generation = n.parent_generations.get(str(p), 0)
                parent_entity = f"sol:{p}:{parent_generation}"
                # If the parent has since been reset, its historical lifecycle is no longer a full Node
                # in the folded state. Keep an explicit superseded entity so the edge stays resolvable
                # without inventing the replacement generation's metric/status.
                ent.setdefault(parent_entity, {
                    "prov:label": f"solution node {p} · generation {parent_generation}",
                    "ll:node_id": p,
                    "ll:generation": parent_generation,
                    "ll:lifecycle": "historical",
                })
                edge = f"{n.id}:{generation}-{p}:{parent_generation}"
                used[f"used:{edge}"] = {"prov:activity": a, "prov:entity": parent_entity}
                wdf.append({"prov:generatedEntity": e, "prov:usedEntity": parent_entity})
        omitted = _research_provenance(st, agent, ent, act, wgb, waw, wdf)
        graph = {"prefix": {"prov": "http://www.w3.org/ns/prov#", "ll": "urn:looplab:"},
                 "entity": ent, "activity": act, "agent": agents,
                 "wasGeneratedBy": wgb, "used": used,
                 "wasAssociatedWith": waw,
                 "wasDerivedFrom": {f"wdf:{i}": d for i, d in enumerate(wdf)}}
        if omitted:
            # A run with hundreds of memos would otherwise ship a graph nobody can load. Say what was
            # cut ON the graph — a silently truncated provenance export is worse than a short one.
            graph["ll:omitted"] = omitted
        return graph

    @router.get("/api/runs/{run_id}/config", response_model=RunConfigResponse)
    def run_config(run_id: str):
        rd = _run_dir(run_id)
        snap = rd / "config.snapshot.json"
        # A torn write (crash mid-save) or a hand-edited snapshot is UNREADABLE, not an internal
        # fault: it used to raise JSONDecodeError into a bare 500 traceback that named neither the
        # file nor the problem. Every other snapshot reader in this package fails closed with an
        # explicit message; so does this one now.
        try:
            current = (json.loads(snap.read_text(encoding="utf-8"))
                       if snap.exists() else Settings().masked_snapshot())
        # UnicodeDecodeError included: `read_text(encoding="utf-8")` raises it on a snapshot holding
        # invalid UTF-8 (a crash mid-multibyte, a hand-edit saved as latin-1), and it is a ValueError
        # but NOT an OSError or JSONDecodeError — so it used to escape into exactly the bare 500
        # traceback this clause exists to replace.
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            # 503 with a code, never a 500 carrying the OSError text (a host path): `http.REFUSALS`.
            raise refusal("config_snapshot_unreadable") from exc
        if not isinstance(current, dict):
            raise refusal("config_snapshot_not_object")
        return _run_config_payload(rd, current)

    def _run_config_payload(rd: Path, snapshot: dict) -> dict:
        """Flat, backward-compatible config plus metadata for immutable run-start semantics.

        A few older UI versions were allowed to rewrite those fields in the snapshot even though the
        engine ignored them on re-entry. Overlay the folded values so both API and form show the policy
        the run actually uses; metadata lets the form render them as read-only without duplicating the
        Python contract in JavaScript.

        The overlay applies exactly where the snapshot CONTRADICTS the run-start record
        (`run_start_pinned_disagreement`), not wherever the two bytes differ: an AUTO sentinel is a
        launch-time request the pin is the resolution OF, so overwriting it here would show — and then
        let the form save back — one run's resolved integer in place of the operator's own spelling.
        """
        # The run-start ROW's fields, not the whole fold (review 2026-09-22, SRV2-11): every value this
        # overlay reads — the pins and the declared environment — is written by `run_started` alone,
        # which `events/replay.py::fold_run_start` replays through the fold's own handler. A full
        # fold here cost the card ledger's finalize on every GET (28 of 43 ms on a 1,141-event log).
        run_start = fold_run_start(srv.events(rd))
        pinned = run_start_pinned_settings(run_start)
        # Keep revision bound to the exact on-disk object, but expose the complete effective Settings
        # projection that resume consumes. Preserve unknown snapshot keys; GET stays read-only and
        # never backfills legacy bytes.
        effective = {**snapshot, **settings_from_snapshot(snapshot).masked_snapshot()}
        mismatches = sorted(
            k for k, value in pinned.items()
            if run_start_pinned_disagreement(k, effective.get(k), value))
        effective.update({k: pinned[k] for k in mismatches})
        # The declared environment gets the SAME overlay for the same reason, one layer down from
        # `RUN_START_PINNED_FIELDS` (see the read-only note below for why it is not a member). It
        # needs one: `looplab run --out <existing dir>` rewrites `config.snapshot.json` from the
        # LAUNCH settings and never reads it back, while `Engine._repin_declared_env` restores the
        # environment from `run_started` — so a re-entry spelling a different value leaves the
        # snapshot holding one the engine does not use, and this panel is where an operator would
        # read it and believe it.
        _recorded_env = getattr(run_start, "eval_env", None)
        if isinstance(_recorded_env, dict) and _recorded_env:
            if effective.get("eval_env") != _recorded_env:
                mismatches = sorted([*mismatches, "eval_env"])
            effective["eval_env"] = dict(_recorded_env)
        from looplab.harness.obligations import EXTERNAL_POLICY_FIELDS
        effective["_looplab_config_meta"] = {
            "config_revision": _run_config_revision(snapshot),
            "run_start_pinned_fields": sorted(pinned),
            "snapshot_mismatch_fields": mismatches,
            # A profile is expanded into explicit snapshot values at launch. Changing only its name
            # later cannot reapply that bundle truthfully, so the server declares it read-only.
            #
            # `eval_env` is read-only for the OTHER reason a field can be: the engine restores it
            # from `run_started` at every re-entry (`_repin_declared_env`, invariant #6), so a PUT
            # here would be accepted, written, and then have no effect on the running or resumed
            # engine. It is deliberately NOT in `RUN_START_PINNED_FIELDS` — that set drives a
            # per-field equality loop against `run_started`'s payload in
            # `search/speculation_quality.py`, and this key is ABSENT from that payload whenever no
            # environment was declared, which is every calibration run. So the refusal is stated
            # here instead of inherited, and the PUT enforces it explicitly below.
            "run_read_only_fields": ["eval_env", "profile", "external_harness",
                                     *(sorted(EXTERNAL_POLICY_FIELDS)
                                       if effective.get("external_harness") else [])],
        }
        return effective

    def _repair_trust_gate_event(rd: Path, requested: str) -> bool:
        """Make snapshot/event dual-write retryable without appending duplicate gate events.

        The idempotence/CAS/lock policy is `events/trust_gate.py::apply_trust_gate`, shared with the
        assistant's settings tool, which had drifted on all three. Only the REFUSAL stays here: a
        409 in the config editor's own words, which the shared writer must not spell for it.
        """
        outcome = apply_trust_gate(rd, requested, source="config_edit")
        if outcome == GATE_WRITE_CONTENDED:
            raise HTTPException(
                409, "the run changed while trust_gate was being saved; retry the edit")
        return outcome == GATE_WRITE_APPENDED

    def _put_run_config_locked(
            rd: Path, snap: Path, incoming: dict, expected_revision: Optional[str],
            expected_generation: str) -> dict:
        """Read/compare/merge/validate/write while the caller holds both config locks."""
        from pydantic import ValidationError
        from looplab.serve.settings_store import _ALLOWED_FIELDS, _SECRET_FIELDS

        if not snap.exists():
            raise HTTPException(
                404, "run has no config.snapshot.json (it predates self-describing runs)")
        try:                                     # same unreadable-vs-fault distinction as the GET
            current = json.loads(snap.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise refusal("config_snapshot_unreadable") from exc
        if not isinstance(current, dict):
            raise refusal("config_snapshot_not_object")
        current_revision = _run_config_revision(current)
        if expected_revision is not None and expected_revision != current_revision:
            raise HTTPException(409, {
                "code": "run_config_revision_conflict",
                "resource": "run_config",
                "message": "Run configuration changed after this form was loaded; reload and retry.",
                "expected_revision": expected_revision,
                "current_revision": current_revision,
            })

        allowed, secret = _ALLOWED_FIELDS, _SECRET_FIELDS
        folded = srv.state(rd)
        pinned = run_start_pinned_settings(folded)
        attempted_pinned_changes = sorted(
            key for key, value in incoming.items()
            if key in pinned and run_start_pinned_disagreement(key, value, pinned[key])
        )
        if attempted_pinned_changes:
            raise HTTPException(
                422,
                "run-start pinned settings cannot be changed after creation: "
                + ", ".join(attempted_pinned_changes)
                + ". Start a new run to use different holdout/verifier semantics.",
            )

        updated = dict(current)
        if ("external_harness" in incoming
                and incoming["external_harness"] != updated.get("external_harness", False)):
            raise HTTPException(422, "external_harness is a run-start mode; start a new run "
                                     "to change which agent owns search and repairs")
        # Repair snapshots written by older servers. These values are not a new policy decision: the
        # RUN-START RECORD has always been the authority used by replay/re-entry, and GET already
        # overlays it.
        #
        # "the event fold" was the wording here until 2026-08-06, and it stopped being true the day
        # the AUTO depth was allowed to ratchet itself down: `st.speculation_depth` became the run's
        # EFFECTIVE treatment rather than run_started's value, and this repair — which needs no
        # operator intent at all, an unrelated `timeout` edit reaches it — wrote that settled value
        # into `config.snapshot.json` as though it were the pin. Measured through this route:
        # run_started pinned 4, the snapshot held -1 (AUTO), GET reported 0, a PUT of `timeout` wrote
        # 0, a PUT restoring -1 came back 422, and the next re-entry refused the run outright.
        # `run_start_pinned_settings` reads the PIN now, and the repair fires only on a genuine
        # disagreement, so the AUTO sentinel survives an unrelated save.
        normalized_pinned = sorted(
            k for k, value in pinned.items()
            if run_start_pinned_disagreement(k, updated.get(k), value))
        updated.update({k: pinned[k] for k in normalized_pinned})
        # A hand-authored/legacy sparse snapshot may omit the mutable trust gate. Preserve the folded
        # policy in that case rather than manufacturing an "audit" downgrade during an unrelated edit.
        updated.setdefault("trust_gate", folded.trust_gate)
        # A profile switch would silently no-op on resume because every old profile field is already
        # explicit. Treat every unequal value (including null) as a read-only-field violation.
        if "profile" in incoming and incoming["profile"] != updated.get("profile"):
            raise HTTPException(422, "profile can't be changed per-run after launch — the snapshot "
                                     "already contains the expanded profile; set the individual "
                                     "fields (trust_gate, confirm_top_k, …) instead")
        # The declared environment shapes RESULTS — it is why a node read one corpus and not another
        # — so re-entry takes it from `run_started` and not from this snapshot. Accepting the write
        # silently would be the worst of the three options: the operator would see it saved, and the
        # run would go on evaluating under the old one.
        if "eval_env" in incoming and incoming["eval_env"] != updated.get("eval_env"):
            raise HTTPException(422, "eval_env can't be changed per-run after launch — every node in "
                                     "this run was evaluated under the environment `run_started` "
                                     "recorded, and re-entry restores it from there, so a change "
                                     "here would be saved and then ignored. Start a NEW run to "
                                     "evaluate under a different environment")

        # The seed is a fact of the run's BIRTH (`engine/seed_from_run.py::recorded_seed_spec`), and
        # this snapshot says whether a Replay re-seeds from that birth row — so the per-run edits are
        # CLEARING it (a Replay then relaunches unseeded) and putting BACK the spec the run was born
        # with, which a mistaken clear otherwise lost for good (critic 2026-09-26: even the exact
        # born-with spec was a 422). Any other value names a run this one was never launched from, and
        # was a way past the launch route's confinement: a PUT of any string, then Replay (critic
        # 2026-09-26, HIGH, driven).
        if "seed_from_run" in incoming:
            # Stored STRIPPED, and `null` is a clear like `""` (critic 2026-09-26: `null` was a 422,
            # the one spelling of "off" an API client would reach for, and a padded value was
            # stored as typed).
            wanted = str(incoming["seed_from_run"] or "").strip()
            incoming = {**incoming, "seed_from_run": wanted}
            if wanted and wanted != str(updated.get("seed_from_run") or "").strip():
                from looplab.engine.seed_from_run import birth_seed_row_at, seed_row_spec
                if wanted != seed_row_spec(birth_seed_row_at(rd)):
                    raise HTTPException(422, "seed_from_run can't be changed per-run after launch — "
                                             "it records the run this one was seeded from, which a "
                                             "Replay seeds again. Clear it to Replay this run "
                                             "unseeded, put back the spec it was born with, or start "
                                             "a NEW run to seed from a different one")

        changed = {}
        for key, value in incoming.items():
            if (key in allowed and key not in secret and key not in RUN_START_PINNED_FIELDS
                    and updated.get(key) != value):
                updated[key] = value
                changed[key] = value
        if ("policy" in changed and settings_from_snapshot(current).external_harness
                and (folded.pending_strategy or {}).get("policy") is not None):
            raise HTTPException(409, {
                "code": "external_strategy_pin_active",
                "message": "A durable set_strategy pin owns the live policy; use set_strategy to switch it.",
            })
        if settings_from_snapshot(current).external_harness:
            from looplab.harness.obligations import EXTERNAL_POLICY_FIELDS
            before_policy = settings_from_snapshot(current)
            after_policy = settings_from_snapshot(updated)
            policy_changes = sorted(key for key in EXTERNAL_POLICY_FIELDS
                                    if getattr(before_policy, key) != getattr(after_policy, key))
            if policy_changes:
                raise HTTPException(422, {
                    "code": "external_policy_fixed",
                    "fields": policy_changes,
                    "message": "Enabled external agent obligations are fixed for this run; start a new run to change them.",
                })
        # Validate the merged config before persistence. Optional fields may deliberately be cleared
        # with null; required fields remain protected by Settings' schema.
        try:
            settings_from_snapshot({
                key: value for key, value in updated.items()
                if key in allowed and key not in secret
            })
        except ValidationError as exc:
            fields = "; ".join(
                f"{'.'.join(str(x) for x in error['loc']) or '?'}: {error['msg']}"
                for error in exc.errors())
            raise HTTPException(422, f"invalid settings — {fields}") from exc
        except Exception as exc:  # noqa: BLE001 - normalize any other coercion failure
            raise HTTPException(422, f"invalid settings: {exc}") from exc

        # This is the last authority check before the first durable mutation. Reset owns this same
        # config lock, so the named generation cannot be replaced between this check and the write.
        current_generation = srv.commands.run_generation(rd)
        if current_generation != expected_generation:
            raise generation_conflict(
                "The run was reset while these settings were being edited.",
                expected=expected_generation, current=current_generation or None,
                remediation="Reload the run's configuration and re-apply your changes.")
        atomic_write_text(snap, json.dumps(updated, indent=2))
        # trust_gate is enforced by the fold, so repair its event while this config transaction is
        # still serialized. A legacy request can retry an ambiguous dual-write failure safely.
        try:
            gate_repaired = _repair_trust_gate_event(rd, updated["trust_gate"])
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            # A FAULT, not a refusal — the one hand-raised 500 under `serve/`, allow-listed by
            # name in `tests/test_refusal_vocabulary.py`: the snapshot persisted and the durable
            # trust-gate append did not, and the client must see that as a PARTIAL write and
            # retry the same PUT (`tests/test_server.py` pins the retry). The exception text stays
            # in the server log: an OSError's carries a host path, and this body reaches the browser.
            logging.getLogger(__name__).warning(
                "config PUT for %s: snapshot updated but trust_gate event append failed: %s",
                rd.name, exc)
            raise HTTPException(
                500, "snapshot updated but trust_gate event append failed; retry the same PUT"
            ) from exc
        return {
            "ok": True,
            "config": _run_config_payload(rd, updated),
            "changed": sorted(changed),
            "normalized_pinned": normalized_pinned,
            "trust_gate_event_appended": gate_repaired,
            "engine_running": _engine_liveness(rd),
        }

    @router.put(
        "/api/runs/{run_id}/config",
        response_model=RunConfigUpdateResponse,
        openapi_extra=request_body_contract(
            RunConfigUpdateRequest, LegacyRunConfigUpdateRequest),
    )
    async def put_run_config(run_id: str, request: Request):
        """Per-run settings edit: rewrite THIS run's config.snapshot.json so a later RESUME re-enters
        the loop with the new values. Resume reads it via `settings_from_snapshot` (cli.py), preserving
        historical defaults for fields absent from an older snapshot. It
        does NOT read the UI's global new-run defaults — so editing the snapshot is the only way to
        change a specific run's settings (e.g. raise `timeout`, enable timeout repair) before continuing it.

        Writing the snapshot is SAFE even while the engine is live: the only other writer is `run` at
        startup (under the singleton lock, before the loop), and a running engine never re-reads the
        snapshot — so a concurrent PUT can't corrupt or race it. A live engine just keeps its in-memory
        settings until it's stopped & resumed; we return `engine_running` so the UI can say "applies on
        the next restart" (and offer a pause→resume to apply now). Only known, non-secret fields are
        applied (masked llm_api_key + any unknown keys preserved); the merged config is validated through
        `Settings()` so a bad value (e.g. n_seeds<1, timeout<=0, bad enum) is rejected 422 — with the
        offending field surfaced — instead of poisoning the next resume."""
        rd = await anyio.to_thread.run_sync(_run_dir, run_id)
        snap = rd / "config.snapshot.json"
        if not await anyio.to_thread.run_sync(snap.exists):
            raise HTTPException(404, "run has no config.snapshot.json (it predates self-describing runs)")
        if (request_agent_token(request)
                and not await anyio.to_thread.run_sync(run_is_external, rd)):
            # The snapshot IS the next resume's settings, and an internal run's resume is the
            # owner's loop: the agent token may not choose its model, budgets or roles (doc 70
            # 70.8, critic crit_v60 F4). On a run launched with `external_harness` it keeps its edit.
            raise agent_token_refused(
                "the agent token cannot edit an internal run's configuration: the owner's next "
                "resume would run the run's own Researcher/Developer loop with it")
        body = await json_object(request)
        has_expected_revision = "expected_revision" in body
        expected_revision = body.get("expected_revision")
        # An explicit null is treated as absent (no CAS), matching the now-nullable request schema; only
        # a present, non-null value must be the 64-char revision.
        if has_expected_revision and expected_revision is not None and (
                not isinstance(expected_revision, str)
                or _SHA256_RE.fullmatch(expected_revision) is None):
            raise HTTPException(400, "expected_revision must be the 64-character config revision")
        # `expected_revision` fences the snapshot BYTES, which is not the same as fencing the RUN.
        # `config.snapshot.json` is deliberately absent from reset's archive list (control.py), so it
        # survives a reset byte-identical — and a revision observed against generation A therefore
        # still matches after the run has been reset into generation B, letting a delayed PUT rewrite
        # the replacement run's settings. `expected_generation` is the fence that actually names the
        # run, so every write must name the exact generation displayed with the edited form.
        expected_generation = body.get(EXPECTED_RUN_GENERATION_FIELD)
        if (not isinstance(expected_generation, str)
                or _RUN_GENERATION_RE.fullmatch(expected_generation) is None):
            raise HTTPException(400, {
                "code": "invalid_run_generation",
                "message": "expected_generation must be the exact generation from the run state.",
                "remediation": "Reload the run before saving its configuration.",
            })
        incoming = body.get("settings", body)
        if not isinstance(incoming, dict):
            raise HTTPException(400, "settings must be a JSON object")
        try:
            # The required OS lock is the cross-process guarantee; the bounded stripe supplies the
            # same guarantee to multiple threads in this process on every supported platform.
            # OFF the event loop. The striped `threading.Lock` (unrelated runs can share a stripe),
            # the required OS interprocess lock, and `_put_run_config_locked`'s `srv.state(rd)` —
            # a full event-log read + fold — are all blocking. Run inline on this `async def`
            # handler's loop, a contended stripe or a large run froze every other client, SSE
            # included, for the whole duration. Every exception below still propagates out of the
            # worker to the same handlers; only the thread the section runs on changes.
            def _write() -> dict:
                with (_run_config_thread_lock(snap),
                      interprocess_lock(Path(str(snap) + ".lock"), required=True)):
                    assert_run_reset_write_allowed(rd)
                    assert_run_deletion_write_allowed(rd)
                    return _put_run_config_locked(
                        rd, snap, incoming, expected_revision, expected_generation)

            return await anyio.to_thread.run_sync(_write)
        except EventStoreLockError as exc:
            raise HTTPException(503, {
                "code": "run_config_lock_unavailable",
                "message": "Run configuration locking is unavailable; no settings were written.",
            }) from exc
        except RunResetFenceError as exc:
            raise HTTPException(409, {
                "code": "run_reset_in_progress",
                "operation_id": exc.operation_id,
                "message": "Replay is replacing this run; settings were not written.",
                "remediation": "Observe or retry that exact Replay operation first.",
            }) from exc
        except RunResetStorageError as exc:
            raise HTTPException(503, {
                "code": "run_reset_fence_unavailable",
                "message": "Replay ownership cannot be verified; settings were not written.",
            }) from exc
        except RunDeletionFenceError as exc:
            raise HTTPException(410, {
                "code": "run_deletion_in_progress",
                "operation_id": exc.operation_id,
                "message": "This run is being deleted; settings were not written.",
                "remediation": "Observe or retry that exact deletion operation first.",
            }) from exc
        except RunDeletionStorageError as exc:
            raise HTTPException(503, {
                "code": "run_deletion_fence_unavailable",
                "message": "Deletion ownership cannot be verified; settings were not written.",
            }) from exc
    # DEPRECATED in OpenAPI only — no behaviour change (review 2026-09-22, SRV2-09): no first-party
    # caller; absent from ui/src, the TUI and the CLI (grep-verified). Kept, not deleted: it is a
    # PUBLIC route, and the flag is the notice a caller this repository cannot see receives.
    @router.get("/api/runs/{run_id}/cost", deprecated=True)
    def run_cost(run_id: str):
        rd = _run_dir(run_id)
        st = srv.state(rd)
        # Historical incident details omitted.
        integrity = srv.log_integrity(rd)
        if st.llm_cost is None:
            # No roll-up exists yet (offline/toy run, or one that has not finalized). The historical
            # body was this zero-filled dict alone, which a client cannot tell from a finished run
            # that genuinely spent nothing — the same "absent is not zero" confusion `priced_calls`
            # fixes one level down. `recorded` says which it is; the zeros stay, so any existing
            # arithmetic client is byte-for-byte unaffected.
            return {"cost": 0.0, "calls": 0, "priced_calls": 0, "total_tokens": 0,
                    "recorded": False, "source_integrity": integrity}
        return {**st.llm_cost, "recorded": True, "source_integrity": integrity}

    @router.get("/api/runs/{run_id}/agents_md", deprecated=True)
    def agents_md(run_id: str):
        """DEPRECATED. Serve a run's AGENTS.md.

        No first-party client reads this — neither `ui/src` nor the TUI mentions it. Marked
        deprecated rather than deleted because it is a PUBLIC route whose outside callers this
        repository cannot see (doc 25 SR-13)."""
        rd = _run_dir(run_id)
        f = rd / "AGENTS.md"
        # Same defence-in-depth the /log and /log-page routes above apply to events.jsonl: `run_dir`
        # confines the DIRECTORY, but `exists()`/`read_text()` follow symlinks, so a crafted AGENTS.md
        # symlink (an imported run bundle, or the sandbox writing into the run dir) would otherwise turn
        # this route into an arbitrary host-file read. Refuse a symlink and anything resolving outside
        # the run dir, and bound the body — an unbounded read of an attacker-sized file is an OOM.
        if f.is_symlink() or not f.exists():
            return PlainTextResponse("")
        if rd.resolve() not in f.resolve().parents:
            return PlainTextResponse("")
        with open(f, "rb") as fh:
            head = fh.read(_ART_MAX_BYTES + 1)
        body = head[:_ART_MAX_BYTES].decode("utf-8", errors="replace")
        if len(head) > _ART_MAX_BYTES:
            body += f"\n\n[truncated at {_ART_MAX_BYTES} bytes]"
        return PlainTextResponse(body)

    return router
