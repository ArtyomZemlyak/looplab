"""Small shared contract for trusted ``spans.jsonl`` append receipts.

The span exporter is the sole supported in-place appender. Readers use its contiguous receipts to
distinguish that operation from an out-of-band same-inode rewrite followed by growth. The journal is
derived diagnostic metadata: absence/corruption never changes trace truth, it only forces a rebuild.
"""
from __future__ import annotations

import shutil
from pathlib import Path

SPAN_APPEND_JOURNAL_NAME = ".spans-append.jsonl"
SPAN_INDEX_NAME = "spans.index.jsonl"
TRACE_TOTAL_MAX_BYTES = 512 * 1024 * 1024
TRACE_CONTROL_RESERVE_BYTES = 64 * 1024 * 1024
# One receipt is small, but charging it before the source append keeps the SUM under the hard cap.
TRACE_APPEND_RECEIPT_RESERVE_BYTES = 4096


class TraceQuotaExceeded(OSError):
    """Diagnostic trace storage exhausted its own cap or the control-plane free reserve."""


def assert_trace_storage_admission(path, *, added_bytes: int, temporary_bytes: int = 0,
                                   max_total_bytes: int = TRACE_TOTAL_MAX_BYTES,
                                   control_reserve_bytes: int = TRACE_CONTROL_RESERVE_BYTES) -> dict:
    """Fail before diagnostic rows consume the event/receipt storage budget.

    ``added_bytes`` is the final growth of spans + index + append journal. ``temporary_bytes`` is
    the extra write amplification needed before an atomic index replace. The source file is never
    truncated to make room: event logs and command receipts are a separate, higher-priority plane.
    """
    source = Path(path)
    if added_bytes < 0 or temporary_bytes < 0:
        raise ValueError("trace storage charges must be non-negative")
    used = 0
    for candidate in (source, source.with_name(SPAN_INDEX_NAME),
                      source.with_name(SPAN_APPEND_JOURNAL_NAME)):
        try:
            st = candidate.lstat()
        except FileNotFoundError:
            continue
        if candidate.is_file() and not candidate.is_symlink():
            used += st.st_size
    free = shutil.disk_usage(source.parent).free
    if used + added_bytes > max_total_bytes or free - temporary_bytes < control_reserve_bytes:
        raise TraceQuotaExceeded(
            f"trace storage quota exhausted (used={used}, added={added_bytes}, "
            f"cap={max_total_bytes}, free={free}, reserve={control_reserve_bytes})")
    return {"used_bytes": used, "free_bytes": free}

# Schema 1 proved "no in-place rewrite" with ``st_ctime_ns``, which is the mutation stamp on POSIX and
# the CREATION stamp on Windows — so a Windows prefix rewrite followed by a legitimate append was
# indistinguishable from a plain append, and readers had to rebuild on every growth there. Schema 2
# carries the descriptor-bound mutation token as well (``FILE_BASIC_INFO.ChangeTime`` on Windows,
# ``st_ctime_ns`` on POSIX), which is exactly the missing proof. Both versions are still READ: a
# schema-1 chain keeps its POSIX fast path and keeps failing closed on Windows, so an index written by
# an older build degrades to a rebuild instead of being trusted on evidence it never carried.
SPAN_APPEND_RECEIPT_SCHEMA = 2
SPAN_APPEND_RECEIPT_SCHEMA_V1 = 1
# Bound retained receipt metadata. Rotation changes the journal inode, deliberately forcing any
# older in-memory/persisted index to rebuild once and checkpoint the compact journal.
SPAN_APPEND_JOURNAL_MAX_BYTES = 4 * 1024 * 1024
