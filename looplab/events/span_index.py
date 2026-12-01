"""Light span index (perf): make the trace views O(structure) instead of O(all-span-bytes).

`spans.jsonl` is the execution-detail payload the trace views read (ADR-17). On a long run it is
DOMINATED by heavy generation I/O — each generation span carries the full re-sent message history
plus its prompt/output/reasoning, so a 1 GB run is ~90 % `input`/`output`/`thinking` bytes. But the
run-level timeline (`build_trace_view(light=True)`) drops all of that; it needs only the light
structure (ids, kind, name, timing, token usage). Reading+parsing the whole 1 GB just to throw 90 %
away is what made opening the trace stall ~15 s (measured: cold `load_spans` of a 476 MB file = 6.4 s,
mostly disk read of bytes the light view discards).

This module keeps a compact **light span index** derived from `spans.jsonl` — the same projection
`traceview._strip_span_io` produces (span minus `input`/`output`/`thinking`), ~30× smaller — plus the
byte `(offset, length)` of each span's line in `spans.jsonl`. So:

  * the timeline reads only the tiny index (16 MB vs 476 MB → sub-second cold);
  * per-span I/O (`/spans/{sid}`) and per-node/-trace detail seek to exact byte offsets instead of
    scanning the whole file.

Built INCREMENTALLY (parse only bytes appended since last read — mirrors
`eventstore._parse_jsonl_region`), cached in-process, and PERSISTED atomically to `spans.index.jsonl`
so a cold/restarted server reads 16 MB, not 1 GB. It is STRICTLY an accelerator: any validation
failure (identity/size mismatch, corruption, offset drift, missing file) falls back to a full rebuild.
Records are the versioned, bounded/redacted trace projection rather than raw durable dictionaries;
`spans.jsonl` remains the sole source of truth and the only place full diagnostics live.
"""
from __future__ import annotations

import errno
import hashlib
import os
import threading
import weakref
from collections import OrderedDict, defaultdict
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import orjson

from looplab.core.atomicio import atomic_write_bytes
from looplab.core.run_deletion import RunDeletionStorageError, load_run_deletion_fence
from looplab.core.run_reset import RunResetStorageError, load_run_reset_marker
from looplab.core.trace_append import (
    SPAN_APPEND_JOURNAL_MAX_BYTES, SPAN_APPEND_JOURNAL_NAME,
    SPAN_APPEND_RECEIPT_SCHEMA, SPAN_APPEND_RECEIPT_SCHEMA_V1, TraceQuotaExceeded,
    assert_trace_storage_admission)
from looplab.core.trace_files import (
    TRACE_JSONL_ROW_MAX_BYTES, TRACE_WRITER_LOCK_NAME, assert_private_trace_file,
    iter_bounded_trace_jsonl_lines as _iter_bounded_trace_jsonl_lines,
    open_private_trace_file, trace_file_change_token, trace_file_identity,
    windows_file_change_time)
from looplab.events.eventstore import (
    JsonlRecordInvalid, interprocess_lock, decode_jsonl_line, scan_jsonl_region)
from looplab.events.traceview import (
    _normalize_span, _strip_span_io, card_research_root_card, claimed_trace_node_id,
    effective_node_id, root_span_generation, root_span_node_id, span_build_trace_claim,
    trace_root_generation, trace_root_node_id, trace_root_span)

# Bump when the persisted record shape changes so an old `spans.index.jsonl` is ignored (rebuilt),
# never mis-read. The index is a cache — a version skew simply triggers one rebuild.
# 12: `_normalize_span` began keeping `build_trace`/`card_build_generation`, and `build_claims` is
# derived from the light rows — a persisted index written by the previous normalizer has neither, so
# it must be rebuilt from source rather than cold-loaded into a claim map that would come up empty.
# 13 (2026-09-08, docs/34 D-04 + D-03): `_h` is now the BOUNDED row digest `_row_digest` computes
# (a different preimage AND a different width), so a v12 file's full-bytes digests must never be
# compared against it — a mismatch would read as corruption on every row, and an equal-width
# coincidence must not be reachable at all. Same bump carries the `card_id` propose dimension: it is
# derived from the light rows this schema already persists, so it needs no new field, but a reader
# that trusts a v12 tail would build it from records the v12 normalizer never validated for it.
_SCHEMA = 13
_INDEX_NAME = "spans.index.jsonl"
_INDEX_LOCK_NAME = ".spans-index.lock"
# Geometric re-persist factor (see `_persist`): re-write the persisted index only when the indexed
# span bytes have grown by this factor since the last write. Bounds a live run's total index-write
# volume to ~O(n) (a handful of full-object PUTs on S3/geesefs) instead of ~O(n²) full rewrites every
# few MB. The first index (from covers 0) always persists.
_PERSIST_GROWTH = 1.5
# Bound the in-process cache by BOTH entry count and source-byte proxy. A 1 GB source's light Python
# dicts measured ~220 MB, so count-only `_CACHE_MAX=3` could retain ~660 MB. Keep at most 1 GiB of
# represented source (or one oversize active index); eviction reloads the persisted accelerator.
_CACHE_MAX = 3
_CACHE_SOURCE_BYTES_MAX = 1024 * 1024 * 1024
# Process-local cold-index windows promoted after an exact source-row read. A client can vary
# ``limit`` across thousands of values, so keep this proof cache bounded independently of the index.
_VERIFIED_WINDOW_MAX = 256
# Bytes read per scan step. The OS readahead does the sequential-throughput work, so this only needs
# to be large enough to amortize the per-chunk scan; keeping it small is what bounds peak RSS to the
# derived index instead of the source file. The shared trace JSONL reader additionally caps a single
# physical row at TRACE_JSONL_ROW_MAX_BYTES, so even a corrupt multi-GB line cannot become its carry.
_SCAN_CHUNK_BYTES = 1024 * 1024
# Full-row detail reads run through a FUSE/S3 file on the deployments this index is meant to
# accelerate. One ``seek`` + ``read`` per selected JSONL row therefore behaves like one ranged GET
# per span (measured on geesefs: ~3.4 ms/span before JSON projection). S3 cannot return disjoint
# ranges in one GET, so join nearby rows into one bounded continuous read and validate only the
# indexed slices from it. 256 KiB is below the measured request-latency break-even at 100 MiB/s;
# the 8 MiB extent cap is the existing physical-row allocation ceiling, so coalescing never raises
# the largest bytes object this reader may allocate.
_FULL_READ_COALESCE_GAP_BYTES = 256 * 1024
_FULL_READ_BATCH_MAX_BYTES = TRACE_JSONL_ROW_MAX_BYTES
# THE ROW-DIGEST PREIMAGE — the decision docs/34 D-04 deferred, made 2026-09-08 and made HERE so
# there is one place to read it (`_row_digest` is the only producer, `_read_full` the only verifier).
# Until this bump every row digest was SHA-256 over the row's FULL bytes, recomputed on the request
# path, where one generation span carries 100 KB+ of `input`/`output`/`thinking` — so a node window
# of 500 such rows re-hashed ~50 MB to prove 500 offsets. The digest is not deleted (that would
# remove the verification this accelerator's "returns None or less, never WRONG data" promise rests
# on); what it runs over is BOUNDED, and the class of corruption it must catch is stated:
#
#   MUST catch — the indexed `(offset, length)` no longer names the row that was indexed: offset
#   drift onto another line, a resized in-place rewrite, a renumbered/reordered log, a persisted
#   index cold-loaded against a different file. Every one of those changes the length or an edge,
#   and both are in the preimage. A truncated tail changes the length. `_read_full` additionally
#   compares the COMPLETE normalized light record — ids, name, kind, timing, usage, attributes —
#   for every row at every read, so attribution metadata is still verified in full at any size.
#
#   Deliberately NOT caught — a same-length mutation strictly INSIDE the heavy middle of a row
#   larger than `_ROW_DIGEST_BOUND_BYTES`. That is not a promise this index gives up, because it
#   never held it usefully: the no-index reader (`traceview.load_spans`) reads those same mutated
#   bytes and reports them as the run's spans, and any mutation landing between the digest and the
#   caller's use is invisible to both. The index owes "the row at this offset is still THIS row",
#   which the bound covers; `spans.jsonl` remains the sole source of truth for what a span SAID.
#
# 8 KiB per edge means the overwhelming majority of spans (every non-generation row) is still hashed
# in FULL — the bound only takes effect where the old cost was paid. 128 bits is a corruption
# detector, not a collision-resistant commitment: an actor who can rewrite `spans.jsonl` in place
# can equally rewrite `spans.index.jsonl` beside it, so widening the digest buys nothing the
# identity/mtime/mutation-token rebuild fences in `get_index` do not already carry, and it halves
# the per-row hex retained in memory and in the persisted index.
_ROW_DIGEST_EDGE_BYTES = 8 * 1024
_ROW_DIGEST_BOUND_BYTES = 2 * _ROW_DIGEST_EDGE_BYTES
_ROW_DIGEST_HEX = 32
# Domain separation: this hash is never a bare SHA-256 of anything, so a full-bytes digest from an
# older index (or a receipt's `append_sha256`) can never be mistaken for one of these by value.
_ROW_DIGEST_PREFIX = b"looplab:span-row:v1\0"
# A contiguous exporter receipt chain is the proof that an index may be extended. Size/mtime alone
# cannot distinguish a true append from an in-place prefix rewrite followed by append, while hashing
# the whole old prefix on every append is O(n²) live I/O. Receipts bind exact appended byte ranges to
# source identity/size/mtime; absent, torn, rotated or inconsistent metadata fails closed to rebuild.

_CACHE: "OrderedDict[str, SpanIndex]" = OrderedDict()
# Only protects the two tiny process-local maps below. Slow source scans, persisted-index reads and
# advisory-lock waits must never hold it: a cold index for run A is unrelated to a cold index for run
# B and the serve threadpool needs to build both concurrently.
_CACHE_LOCK = threading.RLock()
# Weak values keep the registry proportional to paths that are actively using a guard. Every waiter
# owns a strong local reference before releasing ``_CACHE_LOCK``, so one canonical path always maps
# to one RLock for the entire acquire/wait/critical-section lifetime without leaking one lock per run
# ever opened by a long-lived server.
_PATH_LOCKS: "weakref.WeakValueDictionary[str, object]" = weakref.WeakValueDictionary()


def _path_key(path: str | os.PathLike) -> str:
    """Canonical process-local key for cache and writer serialization.

    ``resolve()`` would add a filesystem lookup (and changes failure behaviour for missing/FUSE
    sources); an absolute lexical path is enough to make relative and absolute spellings in this
    process share the same guard.
    """
    return os.path.abspath(os.fspath(path))


def _path_lock(key: str):
    with _CACHE_LOCK:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _cache_get(key: str) -> Optional["SpanIndex"]:
    with _CACHE_LOCK:
        idx = _CACHE.get(key)
        if idx is not None:
            _CACHE.move_to_end(key)
        return idx


def _cache_contains(key: str) -> bool:
    with _CACHE_LOCK:
        return key in _CACHE


def _cache_store(key: str, idx: "SpanIndex") -> None:
    """Publish/move one LRU entry while holding the map lock for dict operations only."""
    with _CACHE_LOCK:
        _CACHE[key] = idx
        _CACHE.move_to_end(key)
        represented = sum(max(0, item.source_size or item.covers) for item in _CACHE.values())
        while (len(_CACHE) > 1
               and (len(_CACHE) > _CACHE_MAX or represented > _CACHE_SOURCE_BYTES_MAX)):
            _old_key, old = _CACHE.popitem(last=False)
            represented -= max(0, old.source_size or old.covers)


@contextmanager
def span_index_write_guard(
        spans_path: str | os.PathLike, *, required: bool = False):
    """Serialize persisted span-index writers with whole-run archive/reset.

    A per-path process lock protects the in-memory cache and the file lock covers another UI server
    process. Reset takes this same guard before publishing its writer marker and keeps it through
    artifact archive, so a cold trace GET cannot recreate generation-A derived data behind the
    archive. Different run paths intentionally do not share the process lock: their source/index
    files and cross-process locks are independent.
    """
    path = Path(_path_key(spans_path))
    lock = _path_lock(str(path))
    with lock:
        manager = interprocess_lock(
            path.with_name(_INDEX_LOCK_NAME), required=required)
        try:
            manager.__enter__()
        except OSError:
            if required:
                raise
            # The index is an optional accelerator. A read-only/FUSE mount that cannot even create
            # the advisory lock must keep trace reads functional; reset passes ``required=True`` and
            # therefore still refuses to archive without this cross-process serialization.
            yield
            return
        try:
            yield
        finally:
            manager.__exit__(None, None, None)


@contextmanager
def span_destructive_write_guard(
        spans_path: str | os.PathLike, *, required: bool = False):
    """Fence canonical trace appends, then own the derived-index writer for a source rewrite.

    Exporters never take the index lock: a live/cold index rebuild can be proportional to the whole
    trace and must not stall the bounded hot queue.  Destructive reset/clear/archive/delete paths take
    this combined guard in the one order ``lifecycle -> trace writer -> span index`` so they cannot
    publish old-source derived offsets or accept a late attempt-A append behind their replacement.
    """
    path = Path(_path_key(spans_path))
    with (interprocess_lock(
              path.with_name(TRACE_WRITER_LOCK_NAME), required=required),
          span_index_write_guard(path, required=required)):
        yield


def _scan_light_stream(stream, base: int, size: int, *,
                       label: str) -> tuple[list[tuple[dict, int, int, str]], int]:
    """`_scan_light` over a descriptor snapshot with bounded chunks *and* bounded rows.

    Complete invalid JSON/non-object rows and rows above TRACE_JSONL_ROW_MAX_BYTES both end the
    readable prefix without advancing ``consumed``. A valid object with an invalid span shape is
    still quarantined individually and consumed. A short read before the snapshotted ``size`` is an
    I/O failure unless iteration deliberately stopped at an oversized row.
    """
    records: list[tuple[dict, int, int, str]] = []
    consumed = base
    for raw in _iter_bounded_trace_jsonl_lines(
            stream, size=size, label=label,
            max_line_bytes=TRACE_JSONL_ROW_MAX_BYTES,
            read_chunk_bytes=_SCAN_CHUNK_BYTES):
        found, end = _scan_light(raw, consumed)
        if end == consumed:
            break                       # a complete corrupt line ends the append-log prefix
        records.extend(found)
        consumed = end
    return records, consumed


def _read_exact(stream, size: int, *, label: str) -> bytes:
    """Read exactly the snapshotted byte count or fail without publishing a partial index.

    Regular files normally satisfy ``read(size)`` in one call, but remote/FUSE file objects may
    legally return a short chunk before EOF. Keep reading in that case; a zero-length chunk before
    ``size`` is reached means the stat/read snapshot is no longer available and must propagate to
    the projection boundary as an I/O failure.
    """
    remaining = max(0, int(size))
    chunks: list[bytes] = []
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            got = size - remaining
            raise OSError(f"short read of {label}: expected {size} bytes, got {got}")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _coalesced_full_read_plan(
        rows: list[int], meta: list[tuple[int, int]], *,
        max_gap_bytes: int = _FULL_READ_COALESCE_GAP_BYTES,
        max_batch_bytes: int = _FULL_READ_BATCH_MAX_BYTES,
) -> list[tuple[int, int, list[tuple[int, int, int]]]]:
    """Plan bounded continuous reads for file-ordered selected rows.

    Each result is ``(offset, length, slices)`` and each slice is
    ``(row, relative_offset, row_length)``. Gaps are bytes belonging to unselected spans; they are
    read only to avoid another remote range request and are never parsed or returned. A malformed
    persisted index whose offsets move backwards/overlap fails closed here instead of letting a
    merged buffer reorder or alias evidence. Repeated references to the exact same row remain
    supported and preserve the old duplicate-output behaviour.
    """
    gap_cap = int(max_gap_bytes)
    batch_cap = int(max_batch_bytes)
    if gap_cap < 0 or batch_cap < 1:
        raise ValueError("trace full-read coalescing bounds must be non-negative")

    plan: list[tuple[int, int, list[tuple[int, int, int]]]] = []
    previous: Optional[tuple[int, int, int]] = None
    for row in sorted(rows):
        off, length = meta[row]
        if (not isinstance(off, int) or isinstance(off, bool) or off < 0
                or not isinstance(length, int) or isinstance(length, bool)
                or length < 1 or length > TRACE_JSONL_ROW_MAX_BYTES):
            raise OSError(getattr(errno, "ESTALE", errno.EIO),
                          "indexed trace row has invalid byte bounds")
        end = off + length
        if previous is not None:
            prior_row, prior_off, prior_end = previous
            duplicate = row == prior_row and off == prior_off and end == prior_end
            if off < prior_end and not duplicate:
                raise OSError(getattr(errno, "ESTALE", errno.EIO),
                              "indexed trace row byte ranges overlap")
        else:
            duplicate = False

        if plan:
            start, extent, slices = plan[-1]
            batch_end = start + extent
            gap = max(0, off - batch_end)
            merged_end = max(batch_end, end)
            if (duplicate or (gap <= gap_cap and merged_end - start <= batch_cap)):
                slices.append((row, off - start, length))
                plan[-1] = (start, merged_end - start, slices)
            else:
                plan.append((off, length, [(row, 0, length)]))
        else:
            plan.append((off, length, [(row, 0, length)]))
        previous = (row, off, end)
    return plan


def _source_region_sha256(stream, offset: int, length: int) -> str:
    """SHA-256 one receipt-bounded source range through a fixed-size streaming buffer."""
    stream.seek(offset)
    remaining = max(0, int(length))
    digest = hashlib.sha256()
    while remaining:
        chunk = stream.read(min(_SCAN_CHUNK_BYTES, remaining))
        if not chunk:
            got = length - remaining
            raise OSError(
                f"short read of trace append: expected {length} bytes, got {got}")
        remaining -= len(chunk)
        digest.update(chunk)
    return digest.hexdigest()


def _decode_sha256(value) -> Optional[str]:
    if not isinstance(value, str) or len(value) != 64:
        return None
    try:
        raw = bytes.fromhex(value)
    except ValueError:
        return None
    if len(raw) != hashlib.sha256().digest_size:
        return None
    return value.lower()


def _row_digest_preimage(data) -> bytes:
    """EXACTLY the bytes `_row_digest` hashes for one source row — the rule, as a value.

    Split out from the digest so the bound is a statable property rather than a timing claim:
    `len(_row_digest_preimage(row))` is what `tests/test_span_index.py` counts, and it is bounded by
    `_ROW_DIGEST_BOUND_BYTES` plus framing for a row of ANY size. It also bounds the copy — a
    `memoryview` slice of a 100 KB row never becomes a 100 KB `bytes` on the request path.

    The LENGTH is in the preimage, not merely implied by the bytes: it is what makes an offset that
    drifted onto a longer or shorter neighbour fail HERE rather than at the JSON parse, and it is
    the half a bounded read cannot otherwise see.
    """
    length = len(data)
    head = b"%s%d\0" % (_ROW_DIGEST_PREFIX, length)
    if length <= _ROW_DIGEST_BOUND_BYTES:
        return head + bytes(data)                # small rows keep the full-bytes strength verbatim
    edge = _ROW_DIGEST_EDGE_BYTES
    return head + bytes(data[:edge]) + bytes(data[length - edge:])


def _row_digest(data) -> str:
    """The BOUNDED identity digest of one exact source row. See `_ROW_DIGEST_PREFIX` above for the
    corruption class this preimage does and does not cover, and `_read_full` for the read that
    verifies it.

    ONE producer, so the preimage rule cannot drift between the scan that mints a digest and the
    read that checks it — the failure `traceview.span_build_trace_claim` was extracted to end. Takes
    `bytes` or a `memoryview` (`_read_full` validates slices of one coalesced batch and must not
    copy a 100 KB row just to hash 16 KiB of it).
    """
    return hashlib.sha256(_row_digest_preimage(data)).hexdigest()[:_ROW_DIGEST_HEX]


def _decode_row_digest(value) -> Optional[str]:
    """Validate an on-disk/in-flight row digest STRUCTURALLY (`_append`'s trust boundary).

    Deliberately not `_decode_sha256`: that one accepts exactly the 64-hex full-bytes shape, and a
    reader that accepted both widths would let a v12 index's digests through into a v13 map, where
    every read would then report the source as corrupt. Widths are how the two are told apart, and
    `_SCHEMA` is what keeps them from ever meeting.
    """
    if not isinstance(value, str) or len(value) != _ROW_DIGEST_HEX:
        return None
    try:
        bytes.fromhex(value)
    except ValueError:
        return None
    return value.lower()


_IS_WINDOWS = os.name == "nt"
_windows_change_time = windows_file_change_time


def _source_change_token(handle, stt) -> Optional[int]:
    """Descriptor-bound mutation token, or ``None`` when correctness cannot be proven."""
    if not _IS_WINDOWS:
        return trace_file_change_token(handle.fileno(), stt)
    token = _windows_change_time(handle.fileno())
    return token if isinstance(token, int) and not isinstance(token, bool) and token > 0 else None


def _source_epoch(identity: tuple, size: int, mtime_ns: int,
                  change_token: Optional[int]) -> Optional[str]:
    """Rewrite epoch that stays fixed across receipt-proven appends.

    Per-row digests make node cursors insensitive to foreign appends on the trusted incremental path.
    They are not, by themselves, an ABA fence for an in-place rewrite that changes a selected row and
    restores its bytes before the route's second observation. This epoch rotates on every rebuild or
    replacement (POSIX ctime or Windows ChangeTime is the descriptor-bound mutation token) but is
    retained across a validated POSIX append chain. An unavailable token has no safe persisted
    identity, so its caller uses only a
    per-rebuild volatile revision and refuses cache reuse.
    """
    if change_token is None:
        return None
    material = orjson.dumps([*identity, size, mtime_ns, change_token])
    return hashlib.sha256(b"looplab:span-source-epoch:v2\0" + material).hexdigest()


def _assert_source_descriptor(handle, path: Path, *, expected_identity=None):
    """Validate an open source descriptor and optionally bind it to an existing index identity."""
    stt = os.fstat(handle.fileno())
    assert_private_trace_file(stt, path)
    identity = trace_file_identity(stt)
    if expected_identity is not None and identity != expected_identity:
        raise OSError(getattr(errno, "ESTALE", errno.EIO),
                      "trace source no longer matches its index", path)
    return stt


def _journal_complete_coverage(stream, size: int) -> int:
    """Last newline boundary in a bounded receipt journal snapshot."""
    if size <= 0:
        return 0
    stream.seek(size - 1)
    if stream.read(1) == b"\n":
        return size
    pos = size
    while pos > 0:
        start = max(0, pos - 65_536)
        stream.seek(start)
        chunk = stream.read(pos - start)
        newline = chunk.rfind(b"\n")
        if newline >= 0:
            return start + newline + 1
        pos = start
    return 0


def _journal_checkpoint(source_path: Path) -> tuple[Optional[tuple[int, int]], int]:
    """Checkpoint committed receipt EOF after a rebuild; invalid metadata stays untrusted."""
    journal = source_path.with_name(SPAN_APPEND_JOURNAL_NAME)
    try:
        with open_private_trace_file(journal, open_file=open) as stream:
            stt = os.fstat(stream.fileno())
            if stt.st_size > SPAN_APPEND_JOURNAL_MAX_BYTES:
                return None, 0
            return trace_file_identity(stt), _journal_complete_coverage(stream, stt.st_size)
    except (FileNotFoundError, OSError):
        return None, 0


_APPEND_RECEIPT_KEYS_V1 = frozenset({
    "schema", "dev", "ino", "before_size", "before_mtime_ns", "before_ctime_ns",
    "after_size", "after_mtime_ns", "after_ctime_ns", "append_sha256",
})
# Schema 2 adds the descriptor-bound mutation token on both sides of the append. The key set stays
# EXACT per version on purpose: a receipt carrying an unknown key is a writer this reader does not
# understand, and the safe answer to that is a rebuild, not a partial read.
_APPEND_RECEIPT_KEYS_V2 = _APPEND_RECEIPT_KEYS_V1 | {"before_change_token", "after_change_token"}
_APPEND_RECEIPT_KEYS_BY_SCHEMA = {
    SPAN_APPEND_RECEIPT_SCHEMA_V1: _APPEND_RECEIPT_KEYS_V1,
    SPAN_APPEND_RECEIPT_SCHEMA: _APPEND_RECEIPT_KEYS_V2,
}


def _decode_append_receipt(raw: bytes) -> Optional[dict]:
    if not raw.endswith(b"\n"):
        return None
    try:
        value = orjson.loads(raw)
    except orjson.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    expected_keys = _APPEND_RECEIPT_KEYS_BY_SCHEMA.get(value.get("schema"))
    if expected_keys is None or set(value) != expected_keys:
        return None
    for key in ("before_change_token", "after_change_token"):
        # Absent on schema 1; on schema 2 a writer that could not read the token records null rather
        # than a guess. Both are legal and both mean "unproven" to every consumer below.
        token = value.get(key)
        if token is not None and (not isinstance(token, int) or isinstance(token, bool) or token <= 0):
            return None
        value[key] = token
    for key in ("dev", "ino", "before_size", "before_mtime_ns", "before_ctime_ns",
                "after_size", "after_mtime_ns", "after_ctime_ns"):
        item = value.get(key)
        if not isinstance(item, int) or isinstance(item, bool) or item < 0:
            return None
    if value["after_size"] <= value["before_size"]:
        return None
    digest = _decode_sha256(value.get("append_sha256"))
    if digest is None:
        return None
    value["append_sha256"] = digest
    return value


def _validated_append_transition(
        idx: "SpanIndex", source, size: int, mtime_ns: int, ctime_ns: int,
        change_token: Optional[int] = None, *, require_change_token: bool = False,
) -> Optional[tuple[tuple[int, int], int]]:
    """Validate a contiguous receipt chain and only its appended source bytes.

    This is the incremental fast-path authority. Any missing/torn/rotated/forged transition returns
    ``None`` and the caller rebuilds from source truth; it never attempts to repair the journal.

    ``change_token`` is the descriptor-bound mutation token observed on the source right now, and the
    chain must land on it exactly like it lands on size/mtime/ctime. ``require_change_token`` makes
    that proof MANDATORY: Windows sets it because its ``st_ctime_ns`` is a creation stamp and so
    cannot witness an in-place prefix rewrite, which leaves the token as the only available witness.
    A schema-1 receipt carries no token, so on Windows it fails closed here — exactly the rebuild
    that platform did unconditionally before.
    """
    journal = idx.path.with_name(SPAN_APPEND_JOURNAL_NAME)
    try:
        with open_private_trace_file(
                journal, expected_identity=idx.append_journal_identity,
                open_file=open) as stream:
            stt = os.fstat(stream.fileno())
            identity = trace_file_identity(stt)
            if (stt.st_size > SPAN_APPEND_JOURNAL_MAX_BYTES
                    or idx.append_journal_covers < 0
                    or idx.append_journal_covers > stt.st_size):
                return None
            stream.seek(idx.append_journal_covers)
            raw_tail = _read_exact(
                stream, stt.st_size - idx.append_journal_covers,
                label="trace append receipts")
    except OSError:
        return None
    if not raw_tail or not raw_tail.endswith(b"\n"):
        return None

    expected_size = idx.source_size
    expected_mtime = idx.mtime_ns
    expected_ctime = idx.ctime_ns
    expected_token = idx.source_change_token
    if (expected_size is None or expected_mtime is None or expected_ctime is None
            or idx.identity is None):
        return None
    if require_change_token and (expected_token is None or change_token is None):
        return None
    for raw in raw_tail.splitlines(keepends=True):
        receipt = _decode_append_receipt(raw)
        if receipt is None:
            return None
        before_token = receipt["before_change_token"]
        after_token = receipt["after_change_token"]
        if require_change_token and (before_token is None or after_token is None):
            return None
        # A token is checked whenever BOTH sides carry one: on POSIX that is redundant with ctime and
        # costs nothing, and it means a schema-2 journal is held to the stricter contract everywhere
        # rather than only on the platform that needed it.
        if before_token is not None and expected_token is not None and before_token != expected_token:
            return None
        if ((receipt["dev"], receipt["ino"]) != idx.identity
                or receipt["before_size"] != expected_size
                or receipt["before_mtime_ns"] != expected_mtime
                or receipt["before_ctime_ns"] != expected_ctime
                or receipt["after_size"] > size
                or _source_region_sha256(
                    source, receipt["before_size"],
                    receipt["after_size"] - receipt["before_size"]
                ) != receipt["append_sha256"]):
            return None
        expected_size = receipt["after_size"]
        expected_mtime = receipt["after_mtime_ns"]
        expected_ctime = receipt["after_ctime_ns"]
        expected_token = after_token if after_token is not None else expected_token
    if (expected_size != size or expected_mtime != mtime_ns or expected_ctime != ctime_ns):
        return None
    if change_token is not None and expected_token is not None and expected_token != change_token:
        return None
    if require_change_token and expected_token != change_token:
        return None
    return identity, stt.st_size


@contextmanager
def _reading(path: Path, handle, offset: int, *, expected_identity=None):
    """Read from `handle` when the caller owns one, else open `path` for this read alone.

    `get_index` opens spans.jsonl ONCE and derives identity/size from `fstat` on that descriptor, so
    passing it down keeps the validation and the bytes on the same inode — a rewrite mid-scan cannot
    splice two generations of the file into one index. The `handle is None` branch preserves the old
    self-contained behaviour for any caller that has no descriptor to lend.
    """
    if handle is None:
        with open_private_trace_file(
                path, expected_identity=expected_identity, open_file=open) as opened:
            opened.seek(offset)
            yield opened
        return
    _assert_source_descriptor(handle, path, expected_identity=expected_identity)
    handle.seek(offset)
    yield handle


def _scan_light(buf: bytes, base: int) -> tuple[list[tuple[dict, int, int, str]], int]:
    """Parse complete JSONL lines from `buf` (a slice of spans.jsonl starting at file offset `base`),
    applying `iter_jsonl`'s durability rules (stop at the first torn/corrupt line). Yields
    `(light_span, off, length, digest)` where `off` is the line-start offset IN THE FILE, `length` is
    the line length WITHOUT the trailing newline, and `digest` is `_row_digest` over that row — its
    length and its bounded edges, which is what IDENTIFIES the row at that offset.
    The digest lets a node-specific conditional reader prove that its heavy I/O rows did not change
    without re-reading them on every unchanged poll. Returns `(records, consumed)`; `consumed` lands
    on a newline boundary (the exact prefix `iter_jsonl` would have accepted), so it is the index's
    coverage watermark."""
    records: list[tuple[dict, int, int, str]] = []
    parsed, consumed = scan_jsonl_region(buf)
    for obj, start, end in parsed:
        # A span that does not normalize is DROPPED but still CONSUMED: it is a well-formed record
        # this projection has no use for, not damage, so it must not stall the watermark.
        normalized = _normalize_span(obj)
        if normalized is not None:
            raw = buf[start:end]
            records.append((_strip_span_io(normalized), base + start, end - start,
                            _row_digest(raw)))
    # `consumed` is the offset of the last complete-newline boundary within buf (a torn/corrupt tail
    # is NOT consumed — it is left for a later top-up once completed). Absolute coverage = base+consumed.
    return records, base + consumed


class SpanIndex:
    """In-memory light-span index for one `spans.jsonl`. `covers` = bytes of spans.jsonl indexed."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.light: list[dict] = []               # light spans, file order (fed to build_trace_view)
        self.meta: list[tuple[int, int]] = []     # (offset, length) in spans.jsonl, parallel to light
        # `_row_digest` of each source row, parallel to ``light``/``meta`` — bounded preimage,
        # 32 hex (docs/34 D-04, closed 2026-09-08; the rule is stated at `_ROW_DIGEST_PREFIX`). This
        # is derived metadata, not trace authority: cold loads validate it structurally and every
        # source rewrite still passes through get_index's identity/mtime/mutation-token fences.
        self.row_digests: list[str] = []
        self.by_sid: dict[str, int] = {}          # span_id -> row
        self.by_tid: dict[str, list[int]] = defaultdict(list)   # trace_id -> rows
        self.node_tids: dict[str, set] = defaultdict(set)       # str(node_id) -> {trace_id}
        # trace_id -> (node_id, generation): the run-scoped BUILD traces a node claims as its own
        # (`traceview.claimed_build_traces`). Built here rather than per read because the claim and
        # the claimed trace are DIFFERENT traces, so only a whole-index view can resolve it — a
        # bounded or `?before=`-anchored window routinely holds one without the other.
        self.build_claims: dict[str, tuple] = {}
        self.build_claim_conflicts: set = set()                 # two nodes claimed it: award neither
        self.node_build_tids: dict[str, set] = defaultdict(set)  # str(node_id) -> {claimed trace_id}
        # THE CARD DIMENSION (docs/34 D-03, closed 2026-09-08): stamped card_id -> {trace_id} of the
        # ROOT `propose` spans that name it. It is a TRACE set, not a row set, because every reader
        # of a research match needs the whole trace anyway (the row reports its span count and its
        # rollup). Built here rather than at read time for the same reason `build_claims` is: the
        # match is one span in a trace nothing else about this card points at, so only a whole-index
        # view can find it — which is precisely what made the card trace scan the entire run.
        self.card_propose_tids: dict[str, set] = defaultdict(set)
        self.covers: int = 0
        self.identity: Optional[tuple] = None
        self.source_epoch: Optional[str] = None
        # Used only when the platform cannot supply a proven mutation token. ``get_index`` rebuilds
        # on every such observation and never persists it, so consecutive source snapshots cannot
        # accidentally validate each other even if inode/size/restored-mtime form an ABA.
        self._volatile_source_epoch = os.urandom(32).hex()
        # The complete source size observed by the last successful refresh. It is deliberately
        # separate from ``covers``: a torn/corrupt suffix leaves covers at the last good newline,
        # so comparing a later stat only with covers mistakes an in-place, same-size rewrite for an
        # append. source_size + mtime + the descriptor mutation token identify non-growing mutations
        # while true appends use the receipt chain below. ``ctime_ns`` separately mirrors the writer's
        # append-receipt boundary; on Windows it is creation time and is not the mutation authority.
        self.source_size: Optional[int] = None
        self.mtime_ns: Optional[int] = None
        self.ctime_ns: Optional[int] = None
        self.source_change_token: Optional[int] = None
        # A persisted index is untrusted derived metadata. Its header epoch and row digests may be
        # well-formed yet stale or locally altered, so they cannot authorize a bodyless response
        # until this process has served/verified that exact node window from source bytes. A full
        # source rebuild is already authoritative; cold-loaded windows are promoted individually.
        self._source_derived = False
        self._verified_window_revisions: "OrderedDict[str, None]" = OrderedDict()
        # Cursor/identity of the append receipt journal at the same source snapshot. Growth may top
        # up only through a contiguous chain after this boundary; otherwise source truth is rebuilt.
        self.append_journal_identity: Optional[tuple[int, int]] = None
        self.append_journal_covers: int = 0
        self._persisted_covers: int = -1          # covers at last persist (throttle re-writes)
        # Guards the mutable in-memory maps against a concurrent read. `get_index` runs a `_topup`
        # (append) under this index path's write guard, but the READ methods below are called
        # lock-free by the serve threadpool AFTER get_index returns — so a read that iterates
        # `node_tids`/`by_tid` (or copies `light`) would otherwise race a concurrent topup's
        # `.add()`/`.append()` ("set/dict changed size during iteration"). Reads take a cheap
        # in-memory SNAPSHOT under this lock, then do the (slow) disk seeks OUTSIDE it. Per-INDEX so
        # a read of run A never waits on a slow rebuild of run B. Held strictly inside the path
        # guard's scope in get_index (order: path RLock → _rlock), never the reverse.
        self._rlock = threading.Lock()

    # -- construction --------------------------------------------------------------------------
    def _append(self, light: dict, off: int, length: int, digest: str) -> bool:
        # Normalizes UNCONDITIONALLY, including records `_extend` already normalized during
        # `_scan_light`. That second pass is deliberate: this is the ONE gate every row passes
        # through, and `_load_persisted` feeds it untrusted on-disk records that must be validated
        # here or not at all. The redundancy is cheap by construction — the expensive
        # redaction/entropy fields (input/output/thinking) were stripped on the first pass, so the
        # repeat runs only over the small light record. A pre-validated flag would save that pass at
        # the cost of making the trust boundary opt-in, which is the wrong default for a parser.
        normalized = _normalize_span(light)
        digest = _decode_row_digest(digest)
        if normalized is None or digest is None:
            return False
        light = normalized
        row = len(self.light)
        self.light.append(light)
        self.meta.append((off, length))
        self.row_digests.append(digest)
        sid = light.get("span_id")
        if sid is not None:
            self.by_sid[sid] = row
        tid = light.get("trace_id")
        if tid is not None:
            self.by_tid[tid].append(row)
            attributes = light.get("attributes")
            nid = attributes.get("node_id") if isinstance(attributes, dict) else None
            if nid is not None:
                self.node_tids[str(nid)].add(tid)
                self._claim_build_trace(light, attributes, nid, tid)
            # A research root carries NO node_id (the proposal precedes the node, and
            # `node_build.stamp_proposal_span` refuses to make a run-scoped span name one), so this
            # sits OUTSIDE the branch above rather than beside the claim.
            stamped = card_research_root_card(light)
            if stamped:
                self.card_propose_tids[stamped].add(tid)
        return True

    def _claim_build_trace(self, light: dict, attributes: dict, nid, tid) -> None:
        """Record this span's claim on the run-scoped trace that BUILT its node.

        The per-span DECISION is `traceview.span_build_trace_claim` — one body, called from here per
        appended row and from `claimed_build_traces` per folded list, because two hand-synced copies
        of it could make the indexed route and the no-index fallback answer differently about the
        same node with nothing going red. What stays here is the AGGREGATION, which is genuinely not
        the same as the fold's: an index must make a conflict permanent across later appends.
        """
        claim = span_build_trace_claim(attributes, tid, nid)
        # A contested trace stays dropped for the rest of this index's life. Without this the FIRST
        # claimant's next row would simply re-instate it, which makes the refusal depend on file
        # order — the one thing an attribution rule may not do.
        if claim is None or claim[0] in self.build_claim_conflicts:
            return
        claimed, generation = claim
        prior = self.build_claims.get(claimed)
        if prior is None:
            self.build_claims[claimed] = (nid, generation)
            self.node_build_tids[str(nid)].add(claimed)
        elif str(prior[0]) != str(nid):
            self.build_claim_conflicts.add(claimed)
            self.build_claims.pop(claimed, None)
            self.node_build_tids[str(prior[0])].discard(claimed)

    def _extend(self, records: list[tuple[dict, int, int, str]]) -> None:
        for light, off, length, digest in records:
            self._append(light, off, length, digest)

    def _rebuild(self, size: int, handle=None) -> None:
        # unavailable trace bytes must propagate as unavailable; publishing an empty
        # index here would turn an ACL/read failure into false evidence that the run had no spans.
        # A readable empty source and an unreadable source are different facts. Let I/O failures
        # reach the HTTP projection boundary instead of publishing a complete-looking empty index.
        # `handle` is the descriptor `get_index` already validated by `fstat`; reading through it
        # keeps identity, size and content on ONE inode instead of resolving the pathname again.
        with _reading(self.path, handle, 0, expected_identity=self.identity) as f:
            # Streamed in bounded chunks: the index is ~30x smaller than its source, so a multi-GB
            # trace must never be materialized whole just to derive it. Parsed OUTSIDE the lock (the
            # slow part) and published below only after the pass completes.
            records, consumed = _scan_light_stream(f, 0, size, label="trace source")
        journal_identity, journal_covers = _journal_checkpoint(self.path)
        with self._rlock:                            # publish the new maps atomically vs a lock-free read
            self.light.clear()
            self.meta.clear()
            self.row_digests.clear()
            self.by_sid.clear()
            self.by_tid.clear()
            self.node_tids.clear()
            self.build_claims.clear()
            self.build_claim_conflicts.clear()
            self.node_build_tids.clear()
            self.card_propose_tids.clear()
            self._extend(records)
            self.covers = consumed
            self.append_journal_identity = journal_identity
            self.append_journal_covers = journal_covers
            self._source_derived = True
            self._verified_window_revisions.clear()

    def _topup(self, size: int, handle=None) -> None:
        """Parse only receipt-validated newly appended bytes.

        The caller must validate the append transition first. ``handle`` is `get_index`'s already-
        validated descriptor — see `_rebuild`.
        """
        if size <= self.covers:
            return
        with _reading(
                self.path, handle, self.covers, expected_identity=self.identity) as f:
            old_covers = self.covers
            # Same bounded stream as `_rebuild`: an appended tail is usually small, but the first
            # top-up after a long detach can be arbitrarily large.
            records, consumed = _scan_light_stream(
                f, old_covers, size - old_covers, label="trace tail")   # parsed OUTSIDE the lock
        with self._rlock:                                   # append is atomic vs a lock-free read
            self._extend(records)
            self.covers = consumed

    # -- reads (snapshot the in-memory maps under `_rlock`, then do disk I/O outside it) ---------
    def light_spans(self, limit: Optional[int] = None) -> list[dict]:
        """A SNAPSHOT of the light span list (for `build_trace_view(light=True)`). A copy, not a live
        reference: build_trace_view iterates it while a concurrent `_topup` may append to `self.light`,
        and a plain-reference iteration would silently pick up half-appended tail spans. The dicts
        inside are shared (never mutated after creation), so the copy is shallow and cheap (~ms)."""
        with self._rlock:
            cap = None if limit is None else max(0, int(limit))
            values = self.light if cap is None else (self.light[-cap:] if cap else ())
            return list(values)

    def span_count(self) -> int:
        with self._rlock:
            return len(self.light)

    # DECIDED 2026-09-08 — docs/34 D-04 closed. The per-row hash below no longer re-hashes each
    # selected row's FULL bytes (a generation span carries 100 KB+ of `input`/`output`/`thinking`);
    # it runs `_row_digest`, whose preimage is `length || head 8 KiB || tail 8 KiB` under a
    # domain-separated prefix, so the hashed bytes per row are bounded by `_ROW_DIGEST_BOUND_BYTES`
    # regardless of the row's size. The verification is KEPT, not deleted: the chosen preimage rule
    # and the exact class of corruption it does and does not catch are stated once, at
    # `_ROW_DIGEST_PREFIX`, and `_SCHEMA` 13 is what stops an older index's full-bytes digests from
    # ever being compared against it. The accountant is `tests/test_span_index.py::
    # test_read_full_hashes_bounded_bytes_per_row_not_whole_rows`.
    def _read_full(self, rows: list[int]) -> list[dict]:
        """Read and safely project selected full span lines through bounded coalesced ranges.

        A per-node/-trace/-span view still touches only selected rows plus small bounded gaps, never
        the whole file. Joining nearby rows changes the S3/geesefs cost from one range request per
        span to one per <=8 MiB extent while every selected slice retains the bounded row digest and
        the FULL normalized-light comparison that make this accelerator fail closed. `rows` is a
        snapshot taken under `_rlock` by the caller; the parallel arrays are append-only, so
        existing entries never move while the slow reads run outside that lock.
        """
        out: list[dict] = []
        plan = _coalesced_full_read_plan(rows, self.meta)
        # Offset reads may happen after `get_index` released its source descriptor. Re-open with the
        # same no-follow/type/identity fence so replacing the run's sidecar with a symlink cannot
        # redirect a warm or persisted index into another run's private diagnostics.
        with open_private_trace_file(
                self.path, expected_identity=self.identity, open_file=open) as f:
            for off, length, slices in plan:
                f.seek(off)
                batch = _read_exact(f, length, label="indexed trace span batch")
                view = memoryview(batch)
                for r, relative, row_length in slices:
                    data = view[relative:relative + row_length]
                    if _row_digest(data) != self.row_digests[r]:
                        raise OSError(
                            getattr(errno, "ESTALE", errno.EIO),
                            "indexed trace row no longer matches its source digest", self.path)
                    try:
                        obj = orjson.loads(data)
                    except orjson.JSONDecodeError as exc:
                        raise OSError(
                            getattr(errno, "ESTALE", errno.EIO),
                            "indexed trace row is no longer valid JSON", self.path) from exc
                    if not isinstance(obj, dict):
                        raise OSError(
                            getattr(errno, "ESTALE", errno.EIO),
                            "indexed trace row is no longer an object", self.path)
                    # An offset that drifted onto a DIFFERENT but still-valid span line (bit-rot on a
                    # network mount, or a same-size in-place rewrite the single-span spotcheck missed)
                    # would otherwise be returned as if it were this row's span. Cross-check the
                    # complete normalized light record, not only span_id: attribution metadata chose
                    # membership before this read and is part of the evidence being validated.
                    normalized = _normalize_span(obj)
                    if normalized is None:
                        raise OSError(
                            getattr(errno, "ESTALE", errno.EIO),
                            "indexed trace row is no longer a valid span", self.path)
                    if _strip_span_io(normalized) != self.light[r]:
                        raise OSError(
                            getattr(errno, "ESTALE", errno.EIO),
                            "indexed trace row metadata no longer matches its source", self.path)
                    out.append(normalized)
        return out

    def full_span(self, sid: str) -> Optional[dict]:
        with self._rlock:
            row = self.by_sid.get(sid)
        if row is None:
            return None
        got = self._read_full([row])
        return got[0] if got else None

    def full_spans_for_trace(self, tid: str, limit: Optional[int] = None,
                             *, anchor_sid: Optional[str] = None) -> list[dict]:
        with self._rlock:
            rows = list(self.by_tid.get(tid, ()))
            if anchor_sid is not None:
                anchor = self.by_sid.get(anchor_sid)
                # a caller may find a just-appended span by scanning past this index's
                # snapshot. In an append-only log that missing anchor follows every indexed row, so
                # keep the whole indexed prefix; emptying it would destroy the input_from ancestry.
                if anchor is not None:
                    rows = [row for row in rows if row <= anchor]
            if limit is not None:
                cap = max(0, int(limit))
                rows = rows[-cap:] if cap else []
        return self._read_full(rows)

    def trace_span_count(self, tid: str) -> int:
        with self._rlock:
            return len(self.by_tid.get(tid, ()))

    def _rows_for_node(self, node_id, generation: Optional[int] = None) -> list[int]:
        """Return file-order rows for one node, optionally fenced to one lifecycle generation.

        The generation is a TRACE-root property: descendants inherit the root's lifecycle even when
        their own attributes contain an unrelated retry ``attempt`` or no generation field at all.
        Legacy unstamped traces predate resets and therefore belong only to generation zero.
        Caller holds ``_rlock``.

        The root comes from ``traceview.trace_root_span`` — the SHARED rule both views attribute
        from — never a local re-derivation. This site used to take the first root in FILE order while
        the views take the earliest by ``start``, and the two are not the same order: spans.jsonl is
        written on span CLOSE, so the span that OPENED a trace is usually written LAST. So the fence
        could be read off a DIFFERENT span than the one `build_trace_view` and `build_conversation`
        attribute from, and a node's trace card would then be fenced to a lifecycle nobody else
        believed it was in (doc 25 EV-10, the fourth copy the first cut left behind).

        Stays an in-memory accelerator: ``self.light`` rows are already normalized, so this passes
        the dicts the index ALREADY holds and adds no disk read, no dependency on ``spans.jsonl``
        being complete, and no new failure mode. A truncated/quarantined source simply indexes fewer
        rows here, exactly as before.

        A node also reaches the run-scoped trace that BUILT it — the Card lane's `card_build` and its
        `plan`/`stages`/tool/generation subtree, which run before any node id exists and therefore
        carry none. Those traces are usually not candidates by ``node_tids`` (no row in them names
        the node); they are named by the node's OWN `materialize_node` span, and `build_claims`
        resolved that link over the WHOLE index. See `traceview.claimed_build_traces`.

        ONE PASS OVER THE UNION OF THE TWO CANDIDATE SETS, and that is the fix rather than a tidy-up.
        This was two loops, and a trace can be in BOTH sets — the build trace holds one span stamped
        with the target (a row written after the id was reserved) AND carries the node's claim.
        Neither loop's guards excluded the other's, so every row the two selections share was
        appended TWICE and survived `sorted`: `node_span_count`, `_node_window_snapshot`'s `total`,
        `light_spans_for_node` and `full_spans_for_node` all double-counted, and the last re-read the
        same byte offsets to build a window containing each span twice.
        `traceview._bounded_node_trace_tail` — the no-index half — cannot reach that, because it
        resolves ONE scope per trace in a dict, and the two selections must agree.

        So the SCOPE rule is now that function's, stated once: a trace whose root names no node and
        which this node CLAIMS is scoped by the claim (and is fenced by the CLAIM's lifecycle, never
        by the producer trace's root, which ran before the node existed); anything else is fenced by
        its root generation and scoped by its root node. A claim only ever FILLS a None — a trace
        whose root names a node is already that node's, and the two other readers
        (`_conversation_bands`, `build_trace_view`) consult the claim only on an empty root, so a
        selection that did otherwise would hand the conversation rows it then refuses to render.
        """
        target = str(node_id)
        rows: list[int] = []
        for tid in {*self.node_tids.get(target, ()), *self.node_build_tids.get(target, ())}:
            trace_rows = list(self.by_tid.get(tid, ()))
            if not trace_rows:
                continue
            trace_spans = [self.light[row] for row in trace_rows]
            # A rootless trace is a parent_id CYCLE (corrupt/crafted source only). The shared rule
            # declines to name a root there rather than nominating an arbitrary span, and this
            # follows it into the unstamped default below — the same answer the views reach, instead
            # of reading one span's `generation` as if it were the whole trace's.
            # ONE root resolution for BOTH facts. `trace_root_generation` and `trace_root_node_id`
            # are each `trace_root_span(...)` plus a field read, and that helper rebuilds a `by_id`
            # dict, a roots comprehension and a `min` over the whole trace every call — so asking
            # for the generation and then the node id paid for it twice, per candidate trace, per
            # request, on traces that reach 14,507 spans.
            trace_root = trace_root_span(trace_spans, _normalized=True)
            scope = root_span_node_id(trace_root)
            # Shaped exactly like `_bounded_node_trace_tail`'s `trace_scope` loop, branch for branch,
            # because the two must agree: a CLAIMED build trace is fenced by the CLAIM's lifecycle
            # and never by its root's (it ran before the node existed, so its root carries whatever
            # generation context the producer thread happened to inherit); everything else is fenced
            # by the root's.
            claimed_nid = (claimed_trace_node_id(self.build_claims, tid, generation=generation)
                           if scope is None else None)
            if claimed_nid is not None:
                scope = claimed_nid
            elif generation is not None and root_span_generation(trace_root) != generation:
                continue
            # A trace is only a candidate because `node_tids` saw the target on SOME row, or because
            # this node claims it. Shared long-lived traces can also carry newer rows stamped for
            # other nodes. Filter by the shared per-span-first/root-fallback attribution rule BEFORE
            # totals and tail limits; otherwise another node's newest row consumes the window and the
            # requested node looks empty while its total falsely counts foreign rows.
            rows.extend(
                row for row in trace_rows
                if (effective := effective_node_id(self.light[row], scope)) is not None
                and str(effective) == target
            )
        return sorted(rows)

    def node_build_traces(self, node_id, *, generation: Optional[int] = None) -> dict:
        """The build claims that apply to ONE node — the map `build_conversation` bands with.

        The route reads this beside its bounded window because the two halves of a claim live in
        different traces: an anchored (`?before=`) window that seeks INTO the build legitimately ends
        before the `materialize_node` row that names it, and a projection re-deriving the map from
        the window alone would then drop every span the read had just paid for. Shaped exactly like
        `traceview.claimed_build_traces` so both sides speak one vocabulary.
        """
        target = str(node_id)
        with self._rlock:
            claims = {
                tid: self.build_claims[tid]
                for tid in self.node_build_tids.get(target, ())
                if tid in self.build_claims
                and claimed_trace_node_id(
                    self.build_claims, tid, generation=generation) is not None
            }
        return claims

    def card_trace_spans(self, card_id, *, node_ids=(), node_trace_ids=None) -> tuple[list, dict]:
        """The BOUNDED span selection ONE card's story is assembled from, plus the claim map.

        DEFERRED DECISION D-03 (docs/34), decided 2026-09-08. `serve/appstate.py::card_trace_view`
        used to hand `project_card_trace` the WHOLE run's light span list — a 1 GB run's index is
        ~220 MB of dicts — which the projection then grouped by trace, folded for claims and rescanned
        once per owned node: ~1M predicate evaluations for a card owning 5 nodes on a 200k-span run,
        on the request thread. It could not simply be given the card's own traces, because research
        is matched TWO ways and the first is "a root `propose` span carrying this `card_id`", which
        lives in a trace the card does not own — a trace-scoped selection silently drops the research
        section for the draft/debug/improve paths, which is worse than being slow.

        So the index grew the dimension the decision named (`card_propose_tids`, `_SCHEMA` 13) and
        this method serves BOTH rules by lookup:

          * rule one — the traces of the root `propose` spans stamped with this card;
          * rule two — the traces this card's nodes were created in, which the caller resolves from
            the fold (the only component that knows `idea.card_id` and `node_created.trace_id`).

        The selection is a SUPERSET of what the projection can match, never a pre-decision: whole
        candidate traces are returned (a research row reports its trace's span count and rollup) and
        every wanted node's rows come from `_rows_for_node`, the same selection its own trace view
        reads. The projection's rules are re-applied unchanged over the smaller list, so the answer
        is identical to the whole-run one and only the work differs — pinned both ways by
        `tests/test_card_trace_projection.py::test_narrowed_selection_matches_the_whole_run_projection`
        and by the row accountant in `tests/test_span_index.py`.

        The claim map is returned WITH the spans and not re-derived by the caller: a claim's two
        halves live in different traces and a contested trace is a run-GLOBAL refusal this index
        makes permanent across appends (`_claim_build_trace`), so a map folded from a narrowed
        selection could award a trace the whole-run reading awards to nobody.
        """
        target = str(card_id)
        wanted = [str(node_id) for node_id in (node_ids or ())]
        owned = {str(tid) for tid in (node_trace_ids or {}).values() if tid}
        with self._rlock:
            rows: set[int] = set()
            for tid in {*self.card_propose_tids.get(target, ()), *owned}:
                rows.update(self.by_tid.get(tid, ()))
            for node_id in wanted:
                # Not `light_spans_for_node`: that one copies rows out and applies the window caps
                # this projection does not want. `_rows_for_node` is the row selection itself, and it
                # already resolves the run-scoped BUILD trace a node claims — the rows a card's node
                # section is mostly made of, and the ones a `node_tids` lookup alone would miss.
                rows.update(self._rows_for_node(node_id))
            spans = [self.light[row] for row in sorted(rows)]
            claimed = dict(self.build_claims)
        return spans, claimed

    def has_span(self, sid) -> bool:
        """Does this index know the span id a caller wants to anchor a window at?

        The routes' `?before=` refuses an id this index cannot place instead of degrading to the
        tail: a window that silently ignores its anchor answers with the NEWEST spans under an older
        episode's label, which is the one failure worse than showing nothing (the same rule
        `ui/src/traceProjection.js::traceForAttempt` states for a historical attempt).
        """
        if sid is None:
            return False
        with self._rlock:
            return str(sid) in self.by_sid

    def has_node_span(self, node_id, sid, *, generation: Optional[int] = None) -> bool:
        """Can ``sid`` place a window inside this exact node lifecycle?

        ``has_span`` answers only whether an id belongs to the RUN. That is insufficient for the
        per-node ``?before=`` routes: accepting another node's (or another generation's) real id cuts
        this node's ordered rows at a foreign global file offset and returns a plausible but wrongly
        captioned window. Resolve membership through the same node/generation selection the eventual
        trace read uses, so validation and projection cannot disagree about the anchor's scope.
        """
        if sid is None:
            return False
        with self._rlock:
            row = self.by_sid.get(str(sid))
            return row is not None and row in self._rows_for_node(node_id, generation)

    def _anchored(self, rows: list[int], before) -> list[int]:
        """Cut an ordered row selection at its anchor. Caller holds ``_rlock``.

        The window a node's trace surfaces read has always been a TAIL, so every step older than
        `limit` spans was unreachable at any limit — raising it only ever extends the same tail, and
        the ceiling that bounds it is real. An anchor SEEKS instead: keep the rows up to and
        including the anchored span, and the caller's own `[-limit:]` then makes the window END
        there. spans.jsonl is append-only and rows are file-ordered, so this is one comparison.

        A `before` this index cannot place keeps the selection UNCUT — the tail — and callers must
        therefore refuse such an id at the boundary (`has_span`); this is deliberately not the place
        that decides, because `full_spans_for_trace`'s anchor has the opposite rule for a good
        reason (an unindexed anchor there is a just-appended span that follows every indexed row).
        """
        if before is None:
            return rows
        anchor = self.by_sid.get(str(before))
        if anchor is None:
            return rows
        return [row for row in rows if row <= anchor]

    def light_spans_for_node(self, node_id, limit: Optional[int] = None, *,
                             generation: Optional[int] = None,
                             before: Optional[str] = None) -> list[dict]:
        """The LIGHT spans of the traces attributed to this node — IN-MEMORY, no disk read (unlike
        `full_spans_for_node`, which seeks each span's full I/O). Lets the node-detail timeline build
        O(node) instead of O(whole run): `build_trace_view(light=True)` over just these yields the SAME
        `nodes[nid]`/`rollup` as over ALL spans. Candidate traces come from `node_tids`, then each
        span is filtered by its own node_id or trace-root fallback so shared traces cannot bleed.
        A generation fence is applied BEFORE the row limit, so abandoned attempts cannot consume the
        current attempt's response window; `before` seeks that window (see `_anchored`)."""
        with self._rlock:
            rows = self._anchored(self._rows_for_node(node_id, generation), before)
            if limit is not None:
                cap = max(0, int(limit))
                rows = rows[-cap:] if cap else []
            return [self.light[row] for row in rows]

    def node_span_count(self, node_id, *, generation: Optional[int] = None) -> int:
        with self._rlock:
            return len(self._rows_for_node(node_id, generation))

    def _node_window_snapshot(self, node_id, limit: Optional[int], *,
                              generation: Optional[int],
                              before: Optional[str] = None) -> tuple[list[int], int, str]:
        """Return selected rows, total and their raw revision while ``_rlock`` is held.

        ``total`` stays the node's FULL row count even when `before` seeks the window: what the
        omission receipt owes the operator is how big this node's trace really is, not how much of it
        happens to lie behind the anchor they chose. `before` is part of the revision material —
        without it two different anchors at one window would mint the same validator and a conditional
        request would be answered 304 with the other anchor's body.
        """
        rows = self._rows_for_node(node_id, generation)
        total = len(rows)
        rows = self._anchored(rows, before)
        if limit is not None:
            cap = max(0, int(limit))
            rows = rows[-cap:] if cap else []
        identity = self.identity
        source_epoch = self.source_epoch or self._volatile_source_epoch
        source_epoch_proven = self.source_epoch is not None
        digests = [self.row_digests[row] for row in rows]
        material = orjson.dumps({
            "schema": _SCHEMA,
            "identity": list(identity) if identity is not None else None,
            "source_epoch": source_epoch,
            "source_epoch_proven": source_epoch_proven,
            "node_id": str(node_id),
            "generation": generation,
            "before": None if before is None else str(before),
            "total": total,
            "rows": digests,
        }, option=orjson.OPT_SORT_KEYS)
        revision = hashlib.sha256(
            b"looplab:node-span-window:v1\0" + material).hexdigest()
        return rows, total, revision

    def node_window_snapshot(self, node_id, limit: Optional[int] = None, *,
                             generation: Optional[int] = None,
                             before: Optional[str] = None) -> tuple[str, int, bool]:
        """Opaque exact-content revision for one node's bounded FULL-row window.

        A global source size/mtime token changes when *another* concurrently executing node appends,
        forcing this node's expensive conversation projector to run even though none of its selected
        rows moved. The index already knows the exact selected rows and their row digests, so
        hash that node/generation/window snapshot instead. Relevant append/rewrite changes a row
        digest, membership, total or file identity; a foreign append changes none of them on the
        receipt-proven incremental path. A conservative full rebuild may rotate the source epoch.

        HTTP lifecycle and projection-schema identities live at the route boundary and are mixed
        into the revision there. ``conditional_ok`` is deliberately separate from the digest: a cold
        persisted index may derive a candidate but it cannot authorize 304 until
        ``full_spans_for_node`` verifies that exact window against source bytes. This forces the first
        conditional request through a 200 body read while still letting its post-body CAS attach the
        same stable validator for subsequent polls.
        """
        with self._rlock:
            _rows, total, revision = self._node_window_snapshot(
                node_id, limit, generation=generation, before=before)
            verified = self._source_derived or revision in self._verified_window_revisions
            if revision in self._verified_window_revisions:
                self._verified_window_revisions.move_to_end(revision)
        return revision, total, verified

    def full_spans_for_node(self, node_id, limit: Optional[int] = None, *,
                            generation: Optional[int] = None,
                            before: Optional[str] = None) -> list[dict]:
        """Every FULL span in the traces attributed to this node (a node's create_node + evaluate +
        repair traces). Candidate traces are found in-memory, then spans are retained only when the
        shared per-span-first/root-fallback rule attributes them to this node. Filtering (and an
        optional trace-root lifecycle fence) precedes totals and the row limit, so neither another
        node sharing the trace nor an abandoned attempt can consume the conversation window.
        `before` SEEKS that window to one episode instead of growing it (see `_anchored`)."""
        with self._rlock:                              # snapshot rows — never iterate the live set/lists
            rows, _total, revision = self._node_window_snapshot(
                node_id, limit, generation=generation, before=before)
        spans = self._read_full(rows)
        # Promotion is process-local and happens only after every selected source row passed both its
        # row digest and normalized-light comparison. If a concurrent relevant append changed
        # the window, the route's post-read snapshot computes a different unverified revision.
        with self._rlock:
            current_rows, _current_total, current_revision = self._node_window_snapshot(
                node_id, limit, generation=generation, before=before)
            if current_rows == rows and current_revision == revision:
                self._verified_window_revisions[revision] = None
                self._verified_window_revisions.move_to_end(revision)
                while len(self._verified_window_revisions) > _VERIFIED_WINDOW_MAX:
                    self._verified_window_revisions.popitem(last=False)
        return spans

    # -- persistence ---------------------------------------------------------------------------
    def _persist(self) -> None:
        """Atomically write the light index to `spans.index.jsonl` (header + one line per span with its
        byte offset/length). Throttled GEOMETRICALLY: a live run tops up on every node boundary, and
        re-writing the whole index each time is O(n²) total write volume over the run — and each rewrite
        is a full-object PUT on the S3/geesefs mount the run dir often lives on. So persist only when the
        covered span bytes grew ≥`_PERSIST_GROWTH`× since the last write (plus always the first time):
        a 1 GB run persists ~O(log n) times / ~O(n) total bytes instead of ~covers/8MB full rewrites.
        Trade: the persisted index may lag the in-memory one by up to (1 − 1/g); a fresh process
        cold-loads it then re-parses that bounded tail delta from spans.jsonl — still far cheaper than a
        full rebuild, and the in-memory index (the primary accelerator) is always current."""
        if (self.identity is None or not self.light or self.source_epoch is None
                or self.source_size is None or self.mtime_ns is None
                or self.source_change_token is None):
            return  # nothing/proven-safe to persist (empty source or unavailable mutation token)
        persisted_source_epoch = _source_epoch(
            self.identity, self.source_size, self.mtime_ns, self.source_change_token)
        if persisted_source_epoch is None:
            return
        if self._persisted_covers > 0 and self.covers < self._persisted_covers * _PERSIST_GROWTH:
            return
        # ``get_index`` holds ``span_index_write_guard`` here. Reset publishes its marker while
        # holding that same guard, so this check and the following replace cannot straddle archive.
        # An unreadable marker is also fail-closed for this optional cache write: trace reads may
        # continue from memory/source, but they must not mutate a run whose reset owner is unknown.
        try:
            if (load_run_reset_marker(self.path.parent) is not None
                    or load_run_deletion_fence(self.path.parent) is not None):
                return
        except (RunResetStorageError, RunDeletionStorageError):
            return
        header = {"_idx": _SCHEMA, "covers": self.covers,
                  "dev": self.identity[0], "ino": self.identity[1],
                  # Bind the COLD validator to this exact persisted source boundary. The live index
                  # deliberately retains its epoch across receipt-proven appends so foreign-node
                  # appends do not churn warm ETags; a restart may conservatively rotate once.
                  "source_epoch": persisted_source_epoch,
                  "source_size": self.source_size, "mtime_ns": self.mtime_ns,
                  "ctime_ns": self.ctime_ns,
                  "source_change_token": self.source_change_token,
                  "append_journal_dev": (
                      self.append_journal_identity[0]
                      if self.append_journal_identity is not None else None),
                  "append_journal_ino": (
                      self.append_journal_identity[1]
                      if self.append_journal_identity is not None else None),
                  "append_journal_covers": self.append_journal_covers}
        # One growable buffer, not a list of one bytes object per row plus a second full-size join.
        # The old shape temporarily retained ~2x the serialized index on top of its Python dicts.
        payload = bytearray(orjson.dumps(header))
        payload.append(0x0A)
        for light, (off, length), digest in zip(self.light, self.meta, self.row_digests):
            payload.extend(orjson.dumps({**light, "_o": off, "_l": length, "_h": digest}))
            payload.append(0x0A)
        index_path = self.path.with_name(_INDEX_NAME)
        try:
            prior_size = index_path.lstat().st_size
        except FileNotFoundError:
            prior_size = 0
        except OSError:
            return
        try:
            assert_trace_storage_admission(
                self.path, added_bytes=max(0, len(payload) - prior_size),
                temporary_bytes=len(payload))
            atomic_write_bytes(index_path, payload)
            self._persisted_covers = self.covers
        except TraceQuotaExceeded:
            return  # optional diagnostics yield before the control plane's reserved bytes
        except OSError:
            pass  # a derived cache; a failed persist just means the next cold open rebuilds


def _spotcheck(idx: SpanIndex) -> bool:
    """Cheap O(1) persisted-tail sanity check against the exact indexed source-row digest.

    The descriptor mutation token is the whole-source rewrite fence; this spotcheck additionally
    rejects a damaged derived tail. Any digest mismatch propagates as unavailable here and makes the
    cold loader rebuild rather than silently accepting less or different trace evidence.
    """
    if not idx.light:
        return True
    last = idx.light[-1]
    got = idx._read_full([len(idx.light) - 1])
    return bool(got) and got[0].get("span_id") == last.get("span_id")


def _load_persisted(spans_path: Path, identity: tuple, size: int,
                    mtime_ns: int, ctime_ns: int, source_change_token: int) -> Optional[SpanIndex]:
    """Load `spans.index.jsonl` if it is a valid, current index for this spans.jsonl (fast cold path:
    read ~16 MB instead of re-parsing 1 GB). Returns None on any mismatch → caller rebuilds. Coverage
    is DERIVED from the records actually read (not trusted from the header), so a torn index tail just
    means a smaller covered prefix that the caller tops up from spans.jsonl."""
    ip = spans_path.with_name(_INDEX_NAME)
    idx = SpanIndex(spans_path)
    try:
        # The persisted index is untrusted derived metadata. A run-root symlink/hardlink/FIFO must
        # trigger a source rebuild, never redirect this cold reader or strand its server worker.
        with open_private_trace_file(ip, open_file=open) as f:
            index_size = os.fstat(f.fileno()).st_size
            lines = _iter_bounded_trace_jsonl_lines(
                f, size=index_size, label="persisted span index",
                max_line_bytes=TRACE_JSONL_ROW_MAX_BYTES,
                read_chunk_bytes=_SCAN_CHUNK_BYTES)
            first = next(lines, None)
            if first is None:
                return None
            try:
                header = orjson.loads(first.strip())
            except orjson.JSONDecodeError:
                return None
            if not isinstance(header, dict) or header.get("_idx") != _SCHEMA:
                return None
            if header.get("dev") != identity[0] or header.get("ino") != identity[1]:
                return None  # index was built for a different underlying file (reset/replace)
            observed_size = header.get("source_size")
            observed_mtime = header.get("mtime_ns")
            observed_ctime = header.get("ctime_ns")
            observed_change_token = header.get("source_change_token")
            source_epoch = _decode_sha256(header.get("source_epoch"))
            observed_covers = header.get("covers")
            journal_dev = header.get("append_journal_dev")
            journal_ino = header.get("append_journal_ino")
            journal_covers = header.get("append_journal_covers")
            if (source_epoch is None
                    or not isinstance(observed_size, int) or isinstance(observed_size, bool)
                    or observed_size < 0
                    or not isinstance(observed_mtime, int) or isinstance(observed_mtime, bool)
                    or not isinstance(observed_ctime, int) or isinstance(observed_ctime, bool)
                    or not isinstance(observed_change_token, int)
                    or isinstance(observed_change_token, bool) or observed_change_token <= 0
                    or not isinstance(observed_covers, int) or isinstance(observed_covers, bool)
                    or observed_covers < 0 or observed_covers > observed_size
                    or observed_covers > size
                    or not isinstance(journal_covers, int) or isinstance(journal_covers, bool)
                    or journal_covers < 0 or journal_covers > SPAN_APPEND_JOURNAL_MAX_BYTES
                    or ((journal_dev is None) != (journal_ino is None))
                    or (journal_dev is not None and (
                        not isinstance(journal_dev, int) or isinstance(journal_dev, bool)
                        or journal_dev < 0
                        or not isinstance(journal_ino, int) or isinstance(journal_ino, bool)
                        or journal_ino < 0))
                    or (journal_dev is None and journal_covers != 0)):
                return None
            # A valid-looking header is still untrusted. Binding its epoch to the descriptor-backed
            # mutation boundary prevents an attacker from updating size/mtime/ChangeTime after an
            # in-place source rewrite while retaining the old ETag epoch and row digests.
            if source_epoch != _source_epoch(
                    identity, observed_size, observed_mtime, observed_change_token):
                return None
            # A larger source is the normal append-only path and can top up from coverage — on BOTH
            # platforms now. Growth is not trusted here on its own: the caller still has to validate
            # a contiguous receipt chain before topping up, and on Windows that chain must carry the
            # schema-2 mutation token, which is what stops prefix-rewrite + append from masquerading
            # as pure growth. A non-growing source whose mtime moved was mutated in-place, even when
            # a corrupt suffix made ``covers < size``. None of its cached rows/offsets survive that.
            if (size < observed_size
                    or (size == observed_size
                        and (mtime_ns != observed_mtime
                             or source_change_token != observed_change_token))):
                return None
            last_end = 0
            for raw in lines:
                try:
                    # The persisted index is itself an append-only JSONL file, so it gets the SAME
                    # prefix rule as the log it accelerates — shared rather than re-derived.
                    rec = decode_jsonl_line(raw)
                except JsonlRecordInvalid:
                    break
                if rec is None:
                    continue
                off = rec.pop("_o", None)
                length = rec.pop("_l", None)
                digest = rec.pop("_h", None)
                if (not isinstance(off, int) or isinstance(off, bool)
                        or not isinstance(length, int) or isinstance(length, bool)
                        or _decode_row_digest(digest) is None
                        or off < 0 or length < 0
                        or length + 1 > TRACE_JSONL_ROW_MAX_BYTES
                        or off + length + 1 > observed_covers):
                    # A corrupt/out-of-bounds offset from a damaged persisted index must never reach
                    # `f.read(length)` (a negative length reads the whole file into memory). Treat it
                    # like a torn tail: keep the valid prefix, rebuild the rest from spans.jsonl.
                    break
                if not idx._append(rec, off, length, digest):
                    break
                # +1 for the newline that follows the line in spans.jsonl. The MAXIMUM, not the last
                # row's end: rows are validated INDIVIDUALLY here (a drifted offset is deliberately
                # caught later, at read time, by the row digest — see
                # `test_persisted_index_offset_drift_fails_unavailable_not_wrong_span`), so nothing in
                # this loop proves the file's rows are offset-ordered. Taking the last row's end lets
                # a reordered or overlapping row UNDERSTATE the bytes this index already holds;
                # `_topup` then re-parses that region and appends the same spans a SECOND time, and
                # the duplicates pass both `_spotcheck` (last row only) and `_read_full` (each copy
                # points at a real, digest-matching source line). That is precisely the WRONG data
                # this accelerator promises never to return, so it must not be reachable.
                #
                # THE RESIDUAL, stated because `max()` is the lesser of two evils rather than a
                # clean answer: on an index whose rows are BOTH reordered and holed (`[off=5000…],
                # [off=0…]`, i.e. torn and then partially rewritten), `covers` claims a region no
                # row indexes, `_topup` resumes past it, and those spans are silently omitted. The
                # mirror failure, and not fixable by comparing `off` against `last_end` — that ends
                # the prefix at the reordered row while `covers` still names the hole. Closing it
                # needs a CONTIGUITY rule (`off == last_end`), which this loop cannot assert today
                # because a skipped record legitimately leaves a gap. The read-side digest keeps the
                # omission from becoming wrong DATA; it does not make it visible. Worth revisiting
                # with a covered-ranges receipt rather than one scalar.
                last_end = max(last_end, off + length + 1)
    except OSError:
        return None
    idx.covers = last_end
    if idx.covers > size:
        return None  # spans.jsonl is smaller than the index claims — stale (shrank/rewritten)
    idx.identity = identity
    idx.source_epoch = source_epoch
    # Retain the PERSISTED source boundary until `_index_from_handle` validates every receipt from it
    # to the current descriptor. Assigning current size/mtime here would let the first receipt gap
    # disappear before validation.
    idx.source_size = observed_size
    idx.mtime_ns = observed_mtime
    idx.ctime_ns = observed_ctime
    idx.source_change_token = observed_change_token
    idx.append_journal_identity = (
        (journal_dev, journal_ino) if journal_dev is not None else None)
    idx.append_journal_covers = journal_covers
    idx._persisted_covers = idx.covers   # it IS persisted at this coverage — don't rewrite it unchanged
    try:
        if not _spotcheck(idx):
            return None
    except OSError:
        return None
    return idx


def get_index(spans_path: str | os.PathLike) -> Optional[SpanIndex]:
    """Return the (incrementally-maintained, persisted) light span index for `spans_path`, or None if
    the file does not exist. Cached in-process; tops up from the appended tail on a hit, loads the
    persisted index or rebuilds on a cold miss. Thread-safe."""
    p = Path(_path_key(spans_path))
    key = str(p)
    with span_index_write_guard(p):
        # LSTAT + no-follow OPEN + FSTAT. A run sidecar is a private regular file, never a capability
        # to another path: following `spans.jsonl -> ../other-run/spans.jsonl` would expose that run's
        # prompt/tool diagnostics through every indexed projection. The helper also binds the lstat
        # and descriptor identities, while `_index_from_handle` derives size/mtime from that descriptor
        # alone. Cached indexes are accelerators, not authority once this source becomes unavailable.
        try:
            with open_private_trace_file(p, open_file=open) as handle:
                return _index_from_handle(p, key, handle)
        except FileNotFoundError:
            try:
                os.lstat(p)
            except FileNotFoundError:
                if not _cache_contains(key):
                    return None  # no spans.jsonl (tracing off / pre-tracing run) — caller degrades
                # This run has been OBSERVED to have spans. A source that has since disappeared is an
                # availability failure, not "the run produced no trace" — publishing empty would turn
                # a vanished/renamed file into false evidence. Let it reach the projection boundary,
                # which reports `unavailable`. (Every other OSError propagates unconditionally.)
                raise
            # `open()` reported ENOENT while a following stat still sees the path. This is an
            # availability race/failure, not evidence that the run produced no trace.
            raise


def _index_from_handle(p: Path, key: str, handle) -> SpanIndex:
    """Build/refresh the index for `p` reading exclusively through the caller's open descriptor.

    Split out only so the descriptor's lifetime is a plain `with` in `get_index`; this path's write
    guard is held by that caller for the whole call.
    """
    stt = os.fstat(handle.fileno())
    # Three LOCALS, not a fourth stat signature (doc 25 SC-11). The identity question is already
    # answered by `trace_file_identity` below (= `core/atomicio.same_file_entry`, the replacement
    # tier); these three are never compared as a tuple. Each is threaded separately into
    # `_load_persisted` / `_topup` and compared FIELD BY FIELD against a persisted per-field header
    # and the exporter's `before_*`/`after_*` receipt chain, which is what lets the reuse decision
    # distinguish `shrank` from `non_growth_rewrite` from a true append. Folding them into one
    # signature would collapse three distinguishable outcomes into "equal / not equal" and would
    # re-shape a durable journal for nothing.
    size, mtime_ns, ctime_ns = stt.st_size, stt.st_mtime_ns, stt.st_ctime_ns
    source_change_token = _source_change_token(handle, stt)
    identity = trace_file_identity(stt)
    idx = _cache_get(key)
    # No Windows ChangeTime means inode/size/restored-mtime can form an undetectable ABA. Keep reads
    # available, but rebuild every observation and never consult/publish a persisted validator.
    force_rebuild = source_change_token is None
    if idx is not None:
        # Reuse the cached index only when spans.jsonl is the SAME file grown by pure appends —
        # mirrors EventStore.read_all's guard so a network/FUSE mount can't feed the trace view a
        # stale prefix: `replaced` = a new inode (atomic rewrite/reset), `non_growth_rewrite` = an
        # in-place rewrite that did not grow the LAST OBSERVED source (detected by size/mtime even
        # when a corrupt suffix made covers<size), `shrank` = a truncate/compaction. A same-inode
        # mutation forces a source rebuild rather than reloading a persisted index whose dev/ino and
        # last-row spotcheck can still look valid after a mid-file rewrite. Growing files require a
        # contiguous exporter receipt chain before `_topup`: growth+mtime is otherwise ambiguous
        # between a true append and an in-place rewrite followed by append.
        replaced = idx.identity != identity
        prior_size = idx.source_size if idx.source_size is not None else idx.covers
        shrank = size < prior_size
        non_growth_rewrite = (not replaced and size <= prior_size
                              and ((idx.mtime_ns is not None and mtime_ns != idx.mtime_ns)
                                   or idx.source_change_token is None
                                   or source_change_token != idx.source_change_token))
        force_rebuild = force_rebuild or shrank or non_growth_rewrite
        if not (replaced or force_rebuild):
            transition = None
            if size > prior_size:
                # Windows must PROVE the prefix was untouched rather than infer it: its
                # ``st_ctime_ns`` is a creation stamp, so the schema-2 mutation token
                # (FILE_BASIC_INFO.ChangeTime) is the only available witness of an in-place rewrite.
                # `require_change_token` makes that proof mandatory there, so a schema-1 journal —
                # or one whose writer could not read the token — fails closed and rebuilds, which is
                # exactly what this platform did unconditionally before the receipt carried it.
                transition = _validated_append_transition(
                    idx, handle, size, mtime_ns, ctime_ns, source_change_token,
                    require_change_token=_IS_WINDOWS)
                if transition is None:
                    force_rebuild = True   # growth without a complete writer chain is a rewrite
            if not force_rebuild:
                if idx.covers < size:
                    idx._topup(size, handle)
                if transition is not None:
                    idx.append_journal_identity, idx.append_journal_covers = transition
                idx.source_size = size
                idx.mtime_ns = mtime_ns
                idx.ctime_ns = ctime_ns
                idx.source_change_token = source_change_token
                # Another run's concurrent insertion may have evicted this entry while its slow
                # top-up ran. Re-publish it; the same-path guard prevents a competing instance.
                _cache_store(key, idx)
                idx._persist()
                return idx
    # Cold miss (not cached, replaced, or shrank): load the persisted index if valid, else rebuild.
    idx = None
    if not force_rebuild:
        assert source_change_token is not None
        # No `handle`: this reads the INDEX file, and the one source read it performs (the
        # spotcheck's `_read_full`) re-opens the pathname and relies on the identity CAS to reject a
        # swapped inode. Accepting the caller's descriptor and never using it read as if the
        # one-descriptor rationale extended here, which it does not.
        idx = _load_persisted(p, identity, size, mtime_ns, ctime_ns, source_change_token)
    if idx is None:
        idx = SpanIndex(p)
        idx.identity = identity
        idx.source_epoch = _source_epoch(identity, size, mtime_ns, source_change_token)
        idx._rebuild(size, handle)
    elif idx.source_size is not None and size > idx.source_size:
        transition = _validated_append_transition(
            idx, handle, size, mtime_ns, ctime_ns, source_change_token,
            require_change_token=_IS_WINDOWS)
        if transition is None:
            idx = SpanIndex(p)
            idx.identity = identity
            idx.source_epoch = _source_epoch(identity, size, mtime_ns, source_change_token)
            idx._rebuild(size, handle)
        else:
            if idx.covers < size:
                idx._topup(size, handle)
            idx.append_journal_identity, idx.append_journal_covers = transition
    elif idx.covers < size:
        # Persisted index tail lag within the SAME size/mtime snapshot (throttled/torn cache), not a
        # source append. Re-parse that source suffix without demanding a receipt that never existed.
        idx._topup(size, handle)
    idx.source_size = size
    idx.mtime_ns = mtime_ns
    idx.ctime_ns = ctime_ns
    idx.source_change_token = source_change_token
    _cache_store(key, idx)
    idx._persist()
    return idx


def invalidate(spans_path: str | os.PathLike) -> None:
    """Drop the cached index for a run (after clear_trace/reset rewrites spans.jsonl). The identity/
    size guards in `get_index` already catch a replaced file, so this is belt-and-suspenders."""
    key = _path_key(spans_path)
    # Serialize eviction with a same-path get/reset/delete, but never stall unrelated runs behind it.
    with _path_lock(key):
        with _CACHE_LOCK:
            _CACHE.pop(key, None)
