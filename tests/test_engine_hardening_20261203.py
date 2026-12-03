"""CPU regressions for workspace, holdout, artifact and memory boundaries."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from looplab.core.errors import EnvironmentRefusal
from looplab.engine import artifact_sync, memory, workspace_seed
from looplab.engine.artifact_fence import stale_uses
from looplab.engine.holdout import _candidate_output
from looplab.engine.research_cadence import research_memo_sig


@pytest.mark.parametrize("mode", ["tracked", "all"])
def test_seed_skips_escaping_and_dangling_links(tmp_path, monkeypatch, mode):
    source = tmp_path / "source"
    source.mkdir()
    (tmp_path / "outside").write_text("private")
    (source / "valid").write_text("public")
    (source / "inside").symlink_to("valid")
    (source / "escape").symlink_to(tmp_path / "outside")
    (source / "broken").symlink_to("missing")
    (source / "cycle").symlink_to(".", target_is_directory=True)
    (source / "excluded").mkdir()
    (source / "excluded" / "file").write_text("excluded")
    listing = "valid\0inside\0escape\0broken\0cycle\0excluded/file\0"
    monkeypatch.setattr(workspace_seed.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=listing))
    target = tmp_path / "target"
    workspace_seed.seed_repo_tree(source, target, None, mode, exclude=["excluded"],
                                  hardlink_readonly=True)
    assert sorted(p.name for p in target.iterdir()) == ["inside", "valid"]
    assert not (target / "inside").is_symlink()
    (target / "valid").write_text("candidate modification")
    assert (source / "valid").read_text() == "public"


def test_seed_keeps_existing_file_when_source_changes(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    original = source / "file"
    original.write_text("before")
    target = tmp_path / "target"
    target.mkdir()
    (target / "file").write_text("old seed")
    copy = workspace_seed.shutil.copyfileobj

    def change_during_copy(reader, writer):
        copy(reader, writer)
        original.write_text("changed size after copy")

    monkeypatch.setattr(workspace_seed.shutil, "copyfileobj", change_during_copy)
    with pytest.raises(EnvironmentRefusal, match="changed while copying"):
        workspace_seed.seed_repo_tree(source, target, None, "all")
    assert list(target.iterdir()) == [target / "file"]
    assert (target / "file").read_text() == "old seed"


def test_seed_rejects_existing_linked_destination_directory(tmp_path):
    source = tmp_path / "source"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "file").write_text("public")
    outside = tmp_path / "outside"
    outside.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (target / "nested").symlink_to(outside, target_is_directory=True)
    with pytest.raises(EnvironmentRefusal, match="destination traverses"):
        workspace_seed.seed_repo_tree(source, target, None, "all")
    assert list(outside.iterdir()) == []


def test_holdout_treats_loop_and_unreadable_output_as_missing(tmp_path, monkeypatch):
    (tmp_path / "a").symlink_to("b")
    (tmp_path / "b").symlink_to("a")
    assert _candidate_output(tmp_path, "a/submission.csv", "") is None
    original = Path.resolve

    def denied(self, *args, **kwargs):
        if self.name == "submission.csv":
            raise PermissionError(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", denied)
    assert _candidate_output(tmp_path, "submission.csv", "") is None


def test_link_scan_is_incomplete_on_permission_error(tmp_path, monkeypatch):
    denied = tmp_path / "denied"
    denied.mkdir()
    scan = os.scandir

    def scandir(path):
        if Path(path) == denied:
            raise PermissionError(path)
        return scan(path)

    monkeypatch.setattr(artifact_sync.os, "scandir", scandir)
    assert artifact_sync.links_outside(tmp_path) == ([], False)
    engine = SimpleNamespace(_repo_spec={"data": {"copied": {"path": "/input", "mount": False}}})
    assert artifact_sync.declared_mounts(engine) == {}


def test_remote_readback_survives_mount_timeout():
    def verify(path, *, timeout):
        if path == "mount":
            raise TimeoutError("mount stalled")

    manifest = SimpleNamespace(files=(("artifact", "digest"),), root_sha256="root", verify=verify)
    assert artifact_sync.verify_directory_durability(
        "local", manifest, mount="mount", verify_remote=lambda digest, **kw: digest == "root",
    ) == {"local_verified": True, "mount_verified": "unknown", "remote_verified": True}
    manifest.files = ()
    assert artifact_sync.verify_directory_durability("local", manifest)["local_verified"] == "unknown"


def test_artifact_receipts_refuse_aborted_producer_and_invalid_generation():
    producer = SimpleNamespace(status="evaluated", attempt=1)
    state = SimpleNamespace(nodes={1: producer}, aborted_nodes={1})
    consumer = SimpleNamespace(metric_provenance={"uses": {"1": {"generation": 1}}})
    assert stale_uses(state, consumer) == [1]
    state.aborted_nodes.clear()
    consumer.metric_provenance["uses"]["1"]["generation"] = True
    assert stale_uses(state, consumer) == [1]


def test_memo_signature_preserves_list_boundaries():
    assert research_memo_sig({"open_questions": ["a\nb"]}) != research_memo_sig(
        {"open_questions": ["a", "b"]})


def test_layered_memory_rejects_corruption_and_restores_failed_write(tmp_path, monkeypatch):
    row = {"id": "a", "topic": "topic", "text": "old", "date": "2026-12-03"}
    memory.publish_layered_memory(tmp_path, index="old", current="я" * 6000, decisions=[row])
    with pytest.raises(ValueError, match="12000"):
        memory.publish_layered_memory(tmp_path, index="new", current="я" * 6001, decisions=[row])
    with pytest.raises(ValueError, match="invalid memory"):
        memory.publish_layered_memory(tmp_path, index="new", current="new", decisions=[{}])
    with pytest.raises((TypeError, ValueError)):
        memory.publish_layered_memory(tmp_path, index="new", current="new",
                                      decisions=[dict(row, metadata=object())])
    from looplab.core import atomicio
    write = atomicio.atomic_write_bytes

    def fail_policy(path, data):
        if path.name == "POLICY.json":
            raise PermissionError(path)
        write(path, data)

    monkeypatch.setattr(atomicio, "atomic_write_bytes", fail_policy)
    with pytest.raises(PermissionError):
        memory.publish_layered_memory(tmp_path, index="new", current="new",
                                      decisions=[dict(row, text="new")])
    assert (tmp_path / "INDEX.md").read_text() == "old"
    assert (tmp_path / "current.md").stat().st_size == 12_000
    assert json.loads((tmp_path / "POLICY.json").read_text()) == {"topic": row}


def test_concurrent_memory_publications_and_exact_retry(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from looplab.core import atomicio

    start = Barrier(2)

    def publish(text):
        start.wait(timeout=5)
        row = {"id": text, "topic": "topic", "text": text, "date": "2026-12-03"}
        return memory.publish_layered_memory(tmp_path, index=text, current=text, decisions=[row])

    with ThreadPoolExecutor(max_workers=2) as writers:
        list(writers.map(publish, ["first", "second"]))
    text = (tmp_path / "INDEX.md").read_text()
    assert (tmp_path / "current.md").read_text() == text
    policy = json.loads((tmp_path / "POLICY.json").read_text())
    assert policy["topic"]["id"] == text

    def unexpected_write(*args, **kwargs):
        pytest.fail("an identical projection rewrote a layer")

    monkeypatch.setattr(atomicio, "atomic_write_bytes", unexpected_write)
    memory.publish_layered_memory(tmp_path, index=text, current=text, decisions=[policy["topic"]])


def test_sealed_holdout_denies_empty_and_unreadable_producer(tmp_path, monkeypatch):
    from looplab.engine.holdout import HoldoutGrader

    workdir = tmp_path / "nodes" / "node_1"
    workdir.mkdir(parents=True)
    artifact = workdir / "weights"
    artifact.touch()
    grader = HoldoutGrader(SimpleNamespace(run_dir=tmp_path))
    node = SimpleNamespace(id=1, idea=SimpleNamespace(params={}))
    scorer = {"lockbox": {"producer_artifact": "weights"}}
    run = grader._run_sealed_lockbox_scorer
    assert run(node, scorer, set())["lockbox_status"] == "denied:producer_artifact_unreadable"
    artifact.write_bytes(b"weights")

    original = os.open

    def open_denied(path, *args, **kwargs):
        if Path(path) == artifact:
            raise PermissionError(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_denied)
    assert run(node, scorer, set())["lockbox_status"] == "denied:producer_artifact_unreadable"


@pytest.mark.parametrize("rel", ["cache/data", "deep/cache/data"])
def test_wildcard_exclusion_of_subtrees(rel):
    assert not workspace_seed._seed_rel_allowed(rel, exclude=["**/cache/**"])
