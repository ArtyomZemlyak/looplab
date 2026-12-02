"""Rewrite detection has named strength tiers, and a weaker one is a stated choice (doc 25 SC-11).

Six independent mechanisms answered "was the log replaced under me": blake2b probe signatures,
mtime/ctime pairs, 5-tuple stat signatures with a retry loop, an `(ino, ctime, size, mtime, …)` cache
key, and full descriptor watching. The tuples differed subtly — some omitted `st_dev`, some the
Windows reparse field — each with its own rationale, so a weakness found in one fence had to be
re-derived for every sibling.

The strengths genuinely differ, so this is NOT full unification. What is unified is the vocabulary:

  * `same_file_entry`  — replacement only. Growth keeps the answer; a new inode changes it.
  * `same_file_kind`   — replacement OR a change of what the entry IS (type/mode/reparse point).
  * `file_identity`    — same file AND unchanged. Every way the bytes could have been swapped.

A site needing something between the two says so AGAINST these definitions. This file pins that no
consumer silently spells a third tuple, and pins the three real bugs the unification fixed.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from looplab.core.atomicio import file_identity, same_file_entry, same_file_kind

_PKG = Path(__file__).resolve().parents[1] / "looplab"

# Modules that legitimately keep a NARROWER signature, each with the reason it must state.
DOCUMENTED_VARIANTS = {
    "serve/log_pages.py": "timestamps only; dev/ino and size are checked separately at the read site",
    "serve/scope_sources.py": "lstat/fstat-shared identity; Windows' ctime diverges between them",
    "serve/command_observation.py": "Windows reports a transient ctime difference through fstat",
}


# ------------------------------------------------------------------ the two tiers

def test_the_replacement_tier_answers_replacement_only(tmp_path):
    """Growth must NOT change it — a reader holding a cursor into an append-only log has to keep
    that cursor across normal appends, or every append restarts the read."""
    log = tmp_path / "events.jsonl"
    log.write_bytes(b"one\n")
    before = same_file_entry(log.stat())

    log.write_bytes(b"one\ntwo\n")                      # grew in place
    assert same_file_entry(log.stat()) == before

    replacement = tmp_path / "new"
    replacement.write_bytes(b"one\n")
    os.replace(replacement, log)                       # same name, new inode
    assert same_file_entry(log.stat()) != before


def test_the_full_tier_notices_a_same_size_rewrite_the_weak_tier_cannot(tmp_path):
    """The reason both tiers exist. An A/B/A edit or a restore keeps dev/ino and size; only the
    timestamp fields catch it."""
    log = tmp_path / "events.jsonl"
    log.write_bytes(b"AAAA")
    entry_before, full_before = same_file_entry(log.stat()), file_identity(log.stat())

    os.utime(log, ns=(0, 0))
    log.write_bytes(b"BBBB")                            # same size, in place
    os.utime(log, ns=(10**9, 10**9))

    assert same_file_entry(log.stat()) == entry_before, "the weak tier is deliberately blind here"
    assert file_identity(log.stat()) != full_before, "the full tier must catch a same-size rewrite"


def test_the_kind_tier_survives_growth_but_not_a_mode_change(tmp_path):
    """The middle tier's whole reason to exist: it is a TOCTOU re-validation, so it must hold across
    the normal path (a lock file gains bytes, a run directory gains children) and break the moment the
    entry stops being the entry that was validated."""
    lock = tmp_path / "engine.lock"
    lock.write_bytes(b"1234\n")
    before = same_file_kind(lock.stat())

    lock.write_bytes(b"1234\n5678\n")                  # grew in place — still the same lock
    assert same_file_kind(lock.stat()) == before

    # Authority changed under the probe. Read-only, because that is the one mode change Windows can
    # EXPRESS (its chmod toggles the read-only attribute): 0o600 left st_mode at 0o666 there and the
    # tier had nothing to see (CI run 35804658308, review 2026-09-22 round 2).
    os.chmod(lock, stat.S_IREAD)
    try:
        assert same_file_kind(lock.stat()) != before
    finally:
        os.chmod(lock, stat.S_IREAD | stat.S_IWRITE)
    # ...and the weakest tier cannot see that at all, which is why these fences could not use it.
    assert same_file_entry(lock.stat()) == same_file_entry(lock.stat())


def test_the_kind_tier_refuses_an_entry_that_became_a_different_kind(tmp_path):
    """A regular file swapped for a directory (or a symlink, on the platforms that have them) under
    the same name is the exact substitution `_engine_liveness` and the events-stream fence exist to
    refuse — and `st_dev`/`st_ino` alone can answer it only by luck of inode reuse."""
    entry = tmp_path / "run"
    entry.mkdir()
    before = same_file_kind(entry.lstat())

    entry.rmdir()
    entry.write_bytes(b"not a directory\n")
    assert same_file_kind(entry.lstat()) != before


def test_the_lessons_store_stamp_notices_a_compaction_that_preserved_size_and_mtime(tmp_path):
    """A DRIVEN regression for one of the 2026-09-08 conversions.

    `lessons_store_stamp` gated the cross-run refresh on `(size, mtime_ns)`, but `compact_lessons` /
    `consolidate_lessons_file` REPLACE the store through an atomic rename. A compaction that lands on
    the same byte count with the mtime restored is a different file the old stamp called unchanged —
    so the run kept serving priors from the pre-compaction window until some later write moved the
    size. `file_identity` carries `st_dev`/`st_ino`, so the replacement is visible.
    """
    from looplab.engine.lessons import LessonMemory

    class _Engine:
        memory_dir = str(tmp_path)

    memory = LessonMemory.__new__(LessonMemory)        # the stamp reads nothing else off the engine
    memory._e = _Engine()

    store = tmp_path / "lessons.jsonl"
    store.write_bytes(b'{"statement": "aaa"}\n')
    before = memory.lessons_store_stamp()
    stat_before = store.stat()

    replacement = tmp_path / "lessons.jsonl.tmp"       # same LENGTH, different bytes, then renamed
    replacement.write_bytes(b'{"statement": "bbb"}\n')
    os.utime(replacement, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    os.replace(replacement, store)

    after = memory.lessons_store_stamp()
    assert store.stat().st_size == stat_before.st_size and store.stat().st_mtime_ns == stat_before.st_mtime_ns, (
        "the fixture failed to reproduce a size- and mtime-preserving replacement")
    assert after != before, (
        "the lessons refresh gate served the pre-compaction window: a replaced store read as unchanged")


class _WithAttributes:
    """One real `os.stat_result`, reported with a Windows file-attribute word set.

    A proxy rather than a rebuilt `os.stat_result`: `st_file_attributes` is not one of the ten
    positional fields, so it cannot be constructed on this platform at all, and every other field
    must stay EXACTLY what the filesystem said or the fixture proves the wrong thing.
    """

    def __init__(self, base: os.stat_result, attributes: int) -> None:
        self._base = base
        self.st_file_attributes = attributes

    def __getattr__(self, name):
        return getattr(self._base, name)


def test_the_event_log_trusted_growth_fence_re_verifies_a_changed_attribute_word(tmp_path, monkeypatch):
    """A DRIVEN regression for the 2026-09-08 `EventStore._trusted_growth_stat` conversion.

    That fence answers "is this growth MY OWN append, so the cached prefix needs no proof?" — which
    is the full tier — but spelled `(dev, ino, size, mtime_ns, ctime_ns)` by hand: `file_identity`
    minus `st_file_attributes`, the same omission that let a reparse-point acquisition compare EQUAL
    in three other caches. The fence's answer decides whether `read_all` SKIPS re-validating its
    cached prefix, so a false "mine" is a skipped proof.

    Driven end to end through `append()`, not pinned: the store below really writes a second record,
    and the observable is whether the prefix-verification arm ran (`_full_verified_bytes` advances
    only there). With the old tuple this fixture is equal by construction — asserted, not claimed.
    """
    from looplab.events.eventstore import EventStore

    log = tmp_path / "events.jsonl"
    store = EventStore(log)
    store.append("run_started", {"run_id": "demo", "task_id": "t", "goal": "g", "direction": "min"})
    assert store._cache_bytes > 0 and store._full_verified_bytes == 0, (
        "precondition: the first append seeds the cache and proves no prefix (there was none)")

    # The teeth: the five fields the OLD signature carried are IDENTICAL here, so the hand-rolled
    # tuple could not have told these two observations apart. Only the attribute word differs.
    generation = os.stat(log)
    assert file_identity(_WithAttributes(generation, 0x800))[:-1] == file_identity(generation)[:-1]
    assert file_identity(_WithAttributes(generation, 0x800)) != file_identity(generation)

    real_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda self, *a, **kw: (
        _WithAttributes(real_stat(self, *a, **kw), 0x800) if self == log
        else real_stat(self, *a, **kw)))

    store.append("node_created", {"node_id": 1})
    assert store._full_verified_bytes > 0, (
        "the trusted-growth fence accepted a log whose attribute word moved under it and skipped "
        "the prefix proof")
    assert [e.type for e in store.read_all()] == ["run_started", "node_created"]


def test_the_scope_probe_binds_the_run_directorys_kind_not_its_timestamps(tmp_path):
    """The middle tier, driven where `scope_generate` hand-spelled it.

    `ScopeSourceProbes.probe_key` is the cheap staleness key behind every scope-report GET, and its
    directory component was a hand-written `(dev, ino, mode, file_attributes)` — field-for-field and
    order-for-order `same_file_kind`, which is why naming the tier left the PERSISTED probe digest
    byte-identical. The two halves of the tier are what this drives: a child artifact moves the
    container's mtime and must NOT invalidate a report, while the container changing what it is must.
    """
    from looplab.events.eventstore import EventStore
    from looplab.serve.scope_generate import ScopeSourceProbes
    from looplab.serve.scope_sources import probe_scope_log_sig

    rd = tmp_path / "demo"
    rd.mkdir()
    EventStore(rd / "events.jsonl").append("run_started", {
        "run_id": "demo", "task_id": "t", "goal": "g", "direction": "min"})

    probes = ScopeSourceProbes(type("_Srv", (), {"root": tmp_path})())
    log_sig = probe_scope_log_sig(tmp_path, "demo")
    before = probes.probe_key("demo", log_sig)

    mtime_before = rd.stat().st_mtime_ns
    (rd / "node-1").mkdir()                             # a child artifact, not report evidence
    os.utime(rd, ns=(mtime_before + 10**9, mtime_before + 10**9))
    assert rd.stat().st_mtime_ns != mtime_before, (
        "the fixture failed to move the container's mtime, so the next assertion proves nothing")
    assert probes.probe_key("demo", log_sig) == before, (
        "a child artifact invalidated every scope report on that run")

    # The container's authority changed: read-only, the change Windows can express on a directory
    # too (0o700 left it 0o777 there: CI run 35804658308, review 2026-09-22 round 2).
    os.chmod(rd, stat.S_IREAD | stat.S_IEXEC)
    try:
        assert probes.probe_key("demo", log_sig) != before, (
            "the probe key could not see the run directory stop being the directory it validated")
    finally:
        os.chmod(rd, stat.S_IRWXU)


def test_the_knowledge_index_revision_notices_a_replaced_note(tmp_path):
    """The second driven conversion: `KnowledgeTools._source_revision` keyed the in-memory index on
    `(path, size, mtime_ns)`, so an edited-and-renamed note of the same length with a restored mtime
    kept the OLD embeddings serving `kb_search`."""
    from looplab.tools.knowledge_tools import KnowledgeTools

    note = tmp_path / "one.md"
    note.write_text("alpha beta\n", encoding="utf-8")
    tools = KnowledgeTools(knowledge_dir=str(tmp_path))
    before = tools._source_revision()
    stat_before = note.stat()

    replacement = tmp_path / "one.md.tmp"
    replacement.write_text("gamma delt\n", encoding="utf-8")   # same LENGTH, different bytes
    os.utime(replacement, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    os.replace(replacement, note)

    # The teeth, in the assertion rather than in a claim: the two fields the OLD tuple carried are
    # provably identical here, so the old revision was equal by construction.
    assert (note.stat().st_size, note.stat().st_mtime_ns) == (
        stat_before.st_size, stat_before.st_mtime_ns)
    assert tools._source_revision() != before, (
        "the knowledge index kept a replaced note's stale embedding")


def test_the_full_tier_is_strictly_stronger():
    st = os.stat(__file__)
    assert set(same_file_entry(st)).issubset(set(file_identity(st)))
    assert len(file_identity(st)) > len(same_file_entry(st))


# ------------------------------------------------------------------ the bugs unification fixed

def test_the_state_cache_key_no_longer_omits_st_dev():
    """It keyed on `(str(rd), st_ino, …)`. Inode numbers are only unique per DEVICE, so two runs on
    different filesystems could collide — and the payload served is a whole projected RunState."""
    from looplab.serve import appstate

    import inspect
    source = inspect.getsource(appstate)
    assert "stt.st_ino, stt.st_ctime_ns" not in source, "the hand-rolled cache key is back"
    assert "*file_identity(stt)" in source


def test_the_attention_feed_signature_covers_the_windows_reparse_field(tmp_path, monkeypatch):
    """Three hand-spelled 5-tuples were `file_identity` minus `st_file_attributes`, so a log that
    gained a reparse point compared EQUAL and the cached projection was served for a different file."""
    from types import SimpleNamespace
    from looplab.serve.external_attention import attention_source_identity

    rd = tmp_path / "run"
    rd.mkdir()
    for name in ("events.jsonl", "config.snapshot.json", "harness_checkpoints.jsonl"):
        (rd / name).write_text("{}\n")
    original_stat = Path.stat
    target = [None]

    def probe(path, *args, **kwargs):
        actual = original_stat(path, *args, **kwargs)
        if path.name != target[0]:
            return actual
        fields = {name: getattr(actual, name, 0) for name in
                  ("st_dev", "st_ino", "st_ctime_ns", "st_size", "st_mtime_ns", "st_file_attributes")}
        fields["st_file_attributes"] ^= 0x400  # Windows reparse attribute, all other fields identical.
        return SimpleNamespace(**fields)

    monkeypatch.setattr(Path, "stat", probe)
    baseline = attention_source_identity(rd)
    for index, name in enumerate(("events.jsonl", "config.snapshot.json", "harness_checkpoints.jsonl")):
        target[0] = name
        changed = attention_source_identity(rd)
        assert changed[index] != baseline[index]
        assert all(changed[i] == baseline[i] for i in range(3) if i != index)


def _stat_on_another_device(base: os.stat_result) -> os.stat_result:
    """`base`, moved to a different device and IDENTICAL in every other field.

    Built as a real `os.stat_result` rather than a duck-typed stand-in: the production code reads
    `st_mtime`/`st_ctime` as well as the `_ns` pair, and a shim that happened to omit one would make
    the test pass for the wrong reason.
    """
    # `st_file_attributes` rides along where the platform has it (Windows): it is not one of the ten
    # positional fields, and leaving it out made the copy differ from `base` in MORE than st_dev
    # there (CI run 35804658308). Only where the platform HAS it: Python 3.13 refuses a key the
    # platform's `stat_result` does not define (3.12 ignored it).
    swapped = os.stat_result(
        (base.st_mode, base.st_ino, base.st_dev + 1, base.st_nlink, base.st_uid, base.st_gid,
         base.st_size, base.st_atime, base.st_mtime, base.st_ctime),
        {"st_atime_ns": base.st_atime_ns, "st_mtime_ns": base.st_mtime_ns,
         "st_ctime_ns": base.st_ctime_ns,
         **({"st_file_attributes": base.st_file_attributes}
            if hasattr(base, "st_file_attributes") else {})})
    assert file_identity(swapped)[1:] == file_identity(base)[1:], "only st_dev may differ"
    assert file_identity(swapped) != file_identity(base)
    return swapped


def test_the_run_summary_cache_notices_a_log_that_differs_only_in_st_dev(tmp_path, monkeypatch):
    """`run_projections` keyed on `(st_ino, st_ctime_ns, st_size, st_mtime_ns)` — `file_identity`
    minus BOTH `st_dev` and the Windows reparse field, with no stated reason.

    The reachable wrong outcome is STALE SAME-ID data, not a collision between two runs: the cache is
    keyed by `rd.name`, so run A can never be served run B's summary. What it CAN do is keep serving
    generation A's summary for a run whose events.jsonl was replaced by a file on a different device
    that matches on the four fields it did keep — and inode numbers are synthesized from the path on
    geesefs/s3fs, so a restored or rsynced run dir on a FUSE/S3 mount collides by construction.

    Driven, not pinned: the log below really is re-read and re-folded, and the dashboard row really
    does carry the new goal. A source pin for `file_identity(` would hold with the write site still
    flattening the tuple and the read site still slicing four fields off it.
    """
    from looplab.events.eventstore import EventStore
    from looplab.serve import run_projections
    from looplab.serve.server import make_app

    rd = tmp_path / "demo"
    rd.mkdir()
    log = rd / "events.jsonl"
    EventStore(log).append("run_started", {"run_id": "demo", "task_id": "t", "goal": "g",
                                           "direction": "min"})
    srv = make_app(tmp_path).state.looplab

    assert [s["goal"] for s in run_projections.run_summaries(srv)] == ["g"]
    generation_a = log.stat()
    assert srv.summary_cache, "precondition: the first projection cached a summary"

    # Generation B: the SAME run id, genuinely different bytes, on a different device — with stat
    # numbers that collide with generation A's on every field the hand-rolled signature kept.
    text = log.read_text(encoding="utf-8")
    assert '"goal":"g"' in text
    log.write_text(text.replace('"goal":"g"', '"goal":"b"', 1), encoding="utf-8")
    swapped = _stat_on_another_device(generation_a)
    real_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda self, *a, **kw:
                        swapped if self == log else real_stat(self, *a, **kw))

    assert [s["goal"] for s in run_projections.run_summaries(srv)] == ["b"], (
        "the run-summary cache served generation A for a log it can only tell apart by st_dev")


def test_the_cross_run_cache_notices_a_log_that_gains_a_reparse_point(tmp_path, monkeypatch):
    """`RunStateCache.sig` repeated the full tuple minus `st_file_attributes`, so a Windows
    path that gained a reparse point could keep serving the prior path's folded state.

    Drive the reachable outcome: generation B contains a different goal but reports generation A's
    metadata in every old signature field. The reparse attribute is the only observable change.
    """
    from looplab.events.eventstore import EventStore
    from looplab.tools._runcache import RunStateCache

    rd = tmp_path / "demo"
    rd.mkdir()
    log = rd / "events.jsonl"
    EventStore(log).append("run_started", {"run_id": "demo", "task_id": "t", "goal": "g",
                                           "direction": "min"})
    cache = RunStateCache(tmp_path)

    assert cache.state("demo").goal == "g"
    generation_a = log.stat()

    text = log.read_text(encoding="utf-8")
    assert '"goal":"g"' in text
    log.write_text(text.replace('"goal":"g"', '"goal":"b"', 1), encoding="utf-8")

    class _ReparseGeneration:
        st_file_attributes = 0x400

        def __getattr__(self, name):
            return getattr(generation_a, name)

    generation_b = _ReparseGeneration()
    assert file_identity(generation_b)[:-1] == file_identity(generation_a)[:-1]
    assert file_identity(generation_b) != file_identity(generation_a)
    real_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda self, *a, **kw:
                        generation_b if self == log else real_stat(self, *a, **kw))

    assert cache.state("demo").goal == "b", (
        "the cross-run cache served generation A for a path that gained a reparse point")


def test_trace_revision_keeps_the_cas_format_and_detects_rewrite_and_replacement(
        tmp_path, monkeypatch):
    from looplab.events import traceview

    source = tmp_path / "spans.jsonl"
    source.write_bytes(b'{"span":"a"}\n')
    before = source.stat()
    change_time = 100
    monkeypatch.setattr(traceview, "trace_file_change_token", lambda fd, status: change_time)

    # Encode the client-held revision in the existing wire order.
    old_wire = [before.st_dev, before.st_ino, change_time, before.st_size, before.st_mtime_ns]
    revision = traceview.trace_file_revision(source)
    assert revision == hashlib.sha256(
        json.dumps(old_wire, separators=(",", ":")).encode("ascii")).hexdigest()

    source.write_bytes(b'{"span":"b"}\n')
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = source.stat()
    assert same_file_entry(after) == same_file_entry(before)
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    change_time += 1
    rewritten = traceview.trace_file_revision(source)
    assert rewritten is not None and rewritten != revision

    # Hold the change time fixed to isolate the entry tier during an atomic replacement.
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_bytes(source.read_bytes())
    os.utime(replacement, ns=(after.st_atime_ns, after.st_mtime_ns))
    os.replace(replacement, source)
    swapped = source.stat()
    assert (swapped.st_size, swapped.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert same_file_entry(swapped) != same_file_entry(after)
    replaced = traceview.trace_file_revision(source)
    assert replaced is not None and replaced != rewritten


def test_trace_revision_refuses_a_reparse_point_at_final_probe(tmp_path, monkeypatch):
    from looplab.events.traceview import trace_file_revision

    source = tmp_path / "spans.jsonl"
    source.write_bytes(b"{}\n")
    assert trace_file_revision(source) is not None
    real_lstat = os.lstat
    probes = 0

    def lstat(path, *args, **kwargs):
        nonlocal probes
        observed = real_lstat(path, *args, **kwargs)
        if path == source:
            probes += 1
            if probes == 3:
                attributes = getattr(observed, "st_file_attributes", 0)
                return _WithAttributes(observed, attributes | stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return observed

    monkeypatch.setattr(os, "lstat", lstat)
    assert trace_file_revision(source) is None
    assert probes == 3


@pytest.mark.parametrize("change", ["replace", "rewrite", "reparse"])
def test_scope_report_read_rejects_a_changed_snapshot(tmp_path, monkeypatch, change):
    from looplab.serve.scope_report_store import _read_json_record, _ScopeReportStorageConflict

    report = tmp_path / "report.json"
    report.write_bytes(b'{"headline":"a"}')
    assert _read_json_record(report) == {"headline": "a"}
    real_lstat = Path.lstat
    before = real_lstat(report)
    replacement = tmp_path / "replacement.json"
    replacement.write_bytes(b'{"headline":"b"}')
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    probes = 0

    def lstat(path, *args, **kwargs):
        nonlocal probes
        if path != report:
            return real_lstat(path, *args, **kwargs)
        probes += 1
        if probes == 1:
            return before
        # The descriptor has closed by the final path probe, so replacement works on Windows.
        if change == "replace":
            os.replace(replacement, report)
        elif change == "rewrite":
            report.write_bytes(b'{"headline":"b"}')
            os.utime(report, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))
        after = real_lstat(path, *args, **kwargs)
        assert after.st_size == before.st_size
        if change == "replace":
            assert after.st_mtime_ns == before.st_mtime_ns
            assert same_file_entry(after) != same_file_entry(before)
        elif change == "rewrite":
            assert same_file_kind(after) == same_file_kind(before)
            assert after.st_mtime_ns != before.st_mtime_ns
        else:
            attributes = getattr(after, "st_file_attributes", 0)
            after = _WithAttributes(after, attributes | stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return after

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(_ScopeReportStorageConflict, match="changed or exceeded"):
        _read_json_record(report)
    assert probes == 2


def test_scope_report_read_accepts_windows_path_ctime_disagreement(tmp_path, monkeypatch):
    from _windows_emulation import windows_path_stat_ctime
    from looplab.serve.scope_report_store import _read_json_record

    report = tmp_path / "report.json"
    report.write_bytes(b'{"headline":"a"}')
    answered = windows_path_stat_ctime(monkeypatch)
    assert _read_json_record(report) == {"headline": "a"}
    assert report in answered


def test_scope_report_probe_keeps_the_persisted_digest(tmp_path):
    from types import SimpleNamespace

    from looplab.serve.scope_generate import ScopeSourceProbes

    run = tmp_path / "demo"
    run.mkdir()
    log = run / "events.jsonl"
    log.write_bytes(b"{}\n")
    # The caller supplies the log signature. The probe builds the persisted digest around it.
    log_sig = ["demo", "", 0, 0, 0, 0, 0]
    status = log.lstat()
    stored_key = [
        log_sig, same_file_kind(run.lstat()),
        ["present", status.st_mode, status.st_dev, status.st_ino, status.st_mtime_ns,
         status.st_size, getattr(status, "st_file_attributes", 0), status.st_ctime_ns],
        ["missing"], ["missing"],
    ]
    stored_digest = hashlib.sha256(json.dumps(
        ["observed", stored_key], sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    digest, key = ScopeSourceProbes(SimpleNamespace(root=tmp_path)).probe_receipt("demo", log_sig)
    assert key is not None
    assert digest == stored_digest


# ------------------------------------------------------------------ no third tuple, silently

def _hand_rolled_signature_lines() -> list[str]:
    """Sites that CONSTRUCT a stat signature, outside the module that owns the definitions.

    AST, not grep: the question is whether a TUPLE is being built out of stat fields, which is what a
    signature is. A line that merely reads two fields (`st_size` next to an `st_mtime` sort key) is
    not a competing definition, and a regex over field names cannot tell the two apart — it flagged
    thirty incidental reads.
    """
    import ast as _ast

    from _source_scan import PKG, iter_sources

    def _is_stat_field(node) -> bool:
        return isinstance(node, _ast.Attribute) and node.attr.startswith("st_")

    def _parallel_assignment_values(tree) -> set[int]:
        """Tuple nodes that are the right-hand side of `a, b = st.x, st.y`.

        Python spells multiple assignment with tuple SYNTAX, and the sweep's question is whether a
        signature — a tuple that outlives its statement and is later compared as a unit — is being
        built. `size, mtime_ns, ctime_ns = stt.st_size, stt.st_mtime_ns, stt.st_ctime_ns` builds
        none: it names three locals, and the compiler does not even materialize a tuple. The 2026-09-08
        re-derivation of the ledger found exactly one such site (`events/span_index.py`, whose three
        locals are threaded separately into a per-field persisted header) sitting in the count as a
        false positive — which is worse than noise, because a REAL signature added to that file
        later would have been pre-paid for. The narrowing is deliberately minimal: only a Tuple that
        is an `Assign.value` whose target is itself a Tuple/List, never `sig = (st.st_dev, st.st_ino)`.
        """
        skip: set[int] = set()
        for node in _ast.walk(tree):
            if (isinstance(node, _ast.Assign) and isinstance(node.value, _ast.Tuple)
                    and len(node.targets) == 1
                    and isinstance(node.targets[0], (_ast.Tuple, _ast.List))):
                skip.add(id(node.value))
        return skip

    offenders = []
    # Through `_source_scan`, not a fresh rglob: at least one tracked file carries a UTF-8 BOM, and
    # a guard that walks the package itself decodes it differently from every other guard.
    for path, source in iter_sources():
        rel = path.relative_to(PKG).as_posix()
        if rel == "core/atomicio.py":                   # the owner
            continue
        try:
            tree = _ast.parse(source)
        except SyntaxError:                             # not our business here
            continue
        unpacked = _parallel_assignment_values(tree)
        for node in _ast.walk(tree):
            if not isinstance(node, _ast.Tuple) or id(node) in unpacked:
                continue
            if sum(1 for element in node.elts if _is_stat_field(element)
                   or (isinstance(element, _ast.Call) and element.args
                       and _is_stat_field(element.args[0]))) >= 2:
                offenders.append(f"{rel}:{node.lineno}")
    return offenders


# The SC-11 ledger is closed. New hand-rolled signatures require a documented contract.
UNCONVERTED_SIGNATURE_SITES = 0


def test_no_undocumented_hand_rolled_signatures():
    """Keep the stat-signature conversions in doc 25 SC-11 in force."""
    offenders = sorted(set(_hand_rolled_signature_lines()))
    undeclared = [o for o in offenders if o.split(":")[0] not in DOCUMENTED_VARIANTS]
    assert len(undeclared) <= UNCONVERTED_SIGNATURE_SITES, (
        f"a new hand-rolled stat signature appeared ({len(undeclared)} > "
        f"{UNCONVERTED_SIGNATURE_SITES}): {undeclared}")


def test_the_sites_this_change_converted_stay_converted():
    """The SC-11 conversions and follow-up. These must not reappear in the sweep."""
    # File-granular on purpose: a file belongs here once NOTHING in it spells a signature by hand.
    # 2026-09-08 converted the four hand-spelled `(st_dev, st_ino)` pairs — each asked the
    # replacement question and nothing else, which IS `same_file_entry`, the tier whose whole point
    # is that growth keeps the answer. Two of the four files still carry other signatures
    # (`eventstore`'s trusted-growth tuple, `engine_proc`'s dev/ino/MODE triples), so only the two
    # that came out clean can be pinned here; the other two stay in the ledger count above.
    #
    # The second 2026-09-08 pass took `engine_proc` off that list by naming its triples
    # `same_file_kind`, and added `routers/runs.py`, `engine/lessons.py` and `tools/knowledge_tools.py`
    # — every hand-rolled signature in those four files is now one of the three tiers.
    #
    # The third pass added `events/eventstore.py` (trusted growth is `file_identity`) and
    # `serve/scope_generate.py` (the probe's directory component is `same_file_kind`). NOT
    # `events/span_index.py`: nothing there was ever converted — the sweep simply stopped calling a
    # parallel assignment a signature — so claiming it here would be a conversion that never happened.
    converted = {"serve/routers/attention.py", "serve/appstate.py", "tools/_runcache.py",
                 "engine/resources.py", "serve/run_commands.py", "serve/engine_proc.py",
                 "serve/routers/runs.py", "engine/lessons.py", "tools/knowledge_tools.py",
                 "events/eventstore.py", "serve/scope_generate.py", "events/traceview.py",
                 "serve/scope_report_store.py"}
    offenders = {o.split(":")[0] for o in _hand_rolled_signature_lines()}
    assert not (converted & offenders), (
        f"a converted site went back to a hand-rolled signature: {sorted(converted & offenders)}")


@pytest.mark.parametrize("rel", sorted(DOCUMENTED_VARIANTS))
def test_each_declared_variant_names_the_canonical_it_departs_from(rel):
    """A narrower tuple is fine; a narrower tuple whose reader cannot find what it narrowed is not.
    This is the difference between a decision and an omission."""
    from _source_scan import PKG

    source = (PKG / rel).read_text(encoding="utf-8-sig")
    assert "atomicio.file_identity" in source or "atomicio import" in source, (
        f"{rel} narrows the canonical signature without naming it")


# ------------------------------------------------------------------ no positional read of a field
#
# Review 2026-09-22, SRV2-07 (the read side of doc 25 SC-11):
# `routers/runs.py::_ConceptReplayCache` read the SIZE at [5] of
# `(path, *file_identity(status))` — where [5] is `st_ctime_ns`. The ledger above stops a NEW tuple
# being spelled; nothing stopped a reader indexing the canonical one by a layout it does not own, so
# a same-size rewrite served stale concepts with every signature "converted". The rule below is the
# precise half of "read identity fields by name": a numeric subscript is refused wherever it LANDS on
# a stat field of a value derived from an identity producer. Scoped to `serve/` (the finding's home);
# `events/span_index.py` still reads `same_file_entry` positionally and is outside this sweep.

#: The canonical producers — every position of their result is a stat field.
_IDENTITY_PRODUCERS = frozenset({
    "file_identity", "same_file_entry", "same_file_kind", "trace_file_identity"})


class _IdentityFlow:
    """Which values in ONE module carry a stat identity, and from which position on.

    A value's PREFIX is the first position that is a stat field: 0 for a producer's own result (and
    for a named record or `tuple()`/`list()` built from one — read those by attribute), N for a tuple
    literal whose first splatted producer sits at N (`(str(path), *file_identity(st))` keeps [0], the
    literal's own path). Flow is followed to a fixed point, module-locally and by NAME — precise for
    the shapes `serve/` uses, and a missed flow only ever makes the rule quieter, never wrong:

      * a function returning such a value is a producer at the same prefix;
      * a local name (per function, nested bodies excluded) bound to one;
      * an attribute NAME assigned one anywhere in the module (`source.identity = identity`), and a
        FIELD of a named record constructed with one (`lineage=same_file_entry(st)` makes every
        `<record>.lineage` one);
      * a parameter of any same-module function or method of the called NAME that receives one
        (`self` skipped for an instance method, not for a `@staticmethod`).
    """

    _NESTED = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

    def __init__(self, tree):
        self.functions = [n for n in ast.walk(tree)
                          if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        self.records, self.instance_methods = set(), set()
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            if any(getattr(base, "id", getattr(base, "attr", None)) == "NamedTuple"
                   for base in cls.bases):
                self.records.add(cls.name)
            for item in cls.body:
                if (isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and not any(getattr(d, "id", None) == "staticmethod"
                                    for d in item.decorator_list)):
                    self.instance_methods.add(id(item))
        self.producers: dict[str, int] = {}
        self.params: dict[int, dict[str, int]] = {}
        self.attrs: dict[str, int] = {}
        self._solve()

    @staticmethod
    def _callee(node) -> "str | None":
        if not isinstance(node, ast.Call):
            return None
        return getattr(node.func, "id", getattr(node.func, "attr", None))

    def _body(self, func):
        stack = [n for n in func.body if not isinstance(n, self._NESTED)]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(c for c in ast.iter_child_nodes(node) if not isinstance(c, self._NESTED))

    def prefix(self, expr, local) -> "int | None":
        if isinstance(expr, ast.Call):
            name = self._callee(expr)
            if name in _IDENTITY_PRODUCERS:
                return 0
            if name in self.producers:
                return self.producers[name]
            if name in self.records or name in {"tuple", "list"}:
                args = [*expr.args, *(k.value for k in expr.keywords)]
                if any(self.prefix(arg, local) is not None for arg in args):
                    return 0
            return None
        if isinstance(expr, ast.Tuple):
            return next((index for index, element in enumerate(expr.elts)
                         if isinstance(element, ast.Starred)
                         and self.prefix(element.value, local) is not None), None)
        if isinstance(expr, ast.Name):
            return local.get(expr.id)
        if isinstance(expr, ast.Attribute):
            return self.attrs.get(expr.attr)
        if isinstance(expr, ast.IfExp):
            options = [p for p in (self.prefix(expr.body, local), self.prefix(expr.orelse, local))
                       if p is not None]
            return min(options) if options else None
        return None

    @staticmethod
    def _lower(table: dict, key, value: int) -> bool:
        if key in table and table[key] <= value:
            return False
        table[key] = value
        return True

    def locals_of(self, func) -> dict:
        local = dict(self.params.get(id(func), {}))
        changed = True
        while changed:
            changed = False
            for node in self._body(func):
                if isinstance(node, ast.Assign):
                    targets, value = node.targets, node.value
                elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                    targets, value = [node.target], node.value
                else:
                    continue
                p = self.prefix(value, local)
                if p is None:
                    continue
                for target in targets:
                    if isinstance(target, ast.Name):
                        changed |= self._lower(local, target.id, p)
                    elif isinstance(target, ast.Attribute):
                        changed |= self._lower(self.attrs, target.attr, p)
        return local

    def _solve(self) -> None:
        by_name: dict[str, list] = {}
        for func in self.functions:
            by_name.setdefault(func.name, []).append(func)
        changed = True
        while changed:
            changed = False
            for func in self.functions:
                local = self.locals_of(func)
                for node in self._body(func):
                    if isinstance(node, ast.Return) and node.value is not None:
                        p = self.prefix(node.value, local)
                        if p is not None:
                            changed |= self._lower(self.producers, func.name, p)
                    if self._callee(node) in self.records:
                        # A record FIELD built from a producer is itself one: `version.lineage[1]`
                        # is the same positional read one attribute further down.
                        for keyword in node.keywords:
                            p = self.prefix(keyword.value, local) if keyword.arg else None
                            if p is not None:
                                changed |= self._lower(self.attrs, keyword.arg, p)
                    for callee in by_name.get(self._callee(node), ()):
                        names = [a.arg for a in callee.args.posonlyargs + callee.args.args]
                        if id(callee) in self.instance_methods:
                            names = names[1:]
                        bound = self.params.setdefault(id(callee), {})
                        pairs = [*zip(names, node.args),
                                 *((k.arg, k.value) for k in node.keywords if k.arg)]
                        for name, arg in pairs:
                            p = None if isinstance(arg, ast.Starred) else self.prefix(arg, local)
                            if p is not None:
                                changed |= self._lower(bound, name, p)

    def positional_reads(self) -> list[tuple[int, str]]:
        out = []
        for func in self.functions:
            local = self.locals_of(func)
            for node in self._body(func):
                if isinstance(node, ast.Subscript):
                    p = self.prefix(node.value, local)
                    if p is not None and _lands_on_a_field(node.slice, p):
                        out.append((node.lineno, ast.unparse(node)))
        return out


def _int_literal(node) -> "int | None":
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if (isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)
            and isinstance(node.operand, ast.Constant) and type(node.operand.value) is int):
        return -node.operand.value
    return None


def _lands_on_a_field(index, prefix: int) -> bool:
    """Does a LITERAL index/slice reach a position at or past `prefix`? A computed index is not a
    positional read this rule can judge, so it is left alone; a negative one depends on the width."""
    if isinstance(index, ast.Slice):
        lower = 0 if index.lower is None else _int_literal(index.lower)
        upper = None if index.upper is None else _int_literal(index.upper)
        if lower is None or (index.upper is not None and upper is None):
            return False
        if lower < 0 or (upper is not None and upper < 0):
            return True
        return upper is None or upper > prefix
    value = _int_literal(index)
    return value is not None and (value < 0 or value >= prefix)


def _positional_identity_reads(source: str) -> list[tuple[int, str]]:
    return sorted(set(_IdentityFlow(ast.parse(source)).positional_reads()))


# The defect's own shape, condensed from the pre-fix `routers/runs.py`: the guard must see through a
# local producer, a same-module call into a method, a staticmethod, and an attribute hop — and must
# leave the literal's own [0] (the path) alone, or it would refuse the correct half of the code too.
_SRV2_07_SHAPE = '''
from looplab.core.atomicio import file_identity

def _concept_event_file_identity(path):
    return (str(path.absolute()), *file_identity(path.stat()))

class _Cache:
    @staticmethod
    def _identity_requires_reset(previous, current):
        return current[1:3] != previous[1:3] or current[5] < previous[5]

    def snapshot(self, source, identity):
        reset = self._identity_requires_reset(source.identity, identity)
        grew = identity[5] > source.identity[5]
        source.identity = identity
        return reset or grew

def read(cache, source, path):
    identity = _concept_event_file_identity(path)
    return identity[0], cache.snapshot(source, identity)
'''


def test_the_positional_guard_sees_the_srv2_07_shape_and_spares_the_literal_prefix():
    flagged = {text for _line, text in _positional_identity_reads(_SRV2_07_SHAPE)}
    assert flagged == {"current[1:3]", "previous[1:3]", "current[5]", "previous[5]",
                       "identity[5]", "source.identity[5]"}, flagged


def test_no_positional_read_lands_on_a_stat_identity_field():
    """Every stat-identity field `serve/` reads, it reads by NAME (`.size`, `.st_ino`, …).

    MUTATION: restore `current[5] < previous[5]` in `_ConceptReplayCache._identity_requires_reset`
    (reading a `_ConceptFileVersion` positionally), or `identity[1]` in
    `_legacy_node_log_dir_identity` -> this names the line."""
    from _source_scan import PKG, iter_sources

    offenders = [f"{path.relative_to(PKG).as_posix()}:{line}: {text}"
                 for path, source in iter_sources(PKG / "serve")
                 for line, text in _positional_identity_reads(source)]
    assert not offenders, (
        "a numeric subscript lands on a stat-identity field — read it by name instead:\n  "
        + "\n  ".join(offenders))
