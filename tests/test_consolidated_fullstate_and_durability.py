import json
import random
import shutil
import threading

import pytest

from looplab.core.artifact_manifest import DirectoryManifest, file_sha256, publish_fullstate
from looplab.engine.artifact_fence import allows_artifact_cleanup
from looplab.engine.artifact_sync import verify_directory_durability


def _run(end, state=None):
    rngs = [random.Random(1), random.Random(2)]
    if state is None:
        state = dict(model=0, ema=0, optimizer=0, scheduler=0, sampler=0, batches=[])
    else:
        for rng, rng_state in zip(rngs, state["rng"], strict=True):
            version, internal, cached = rng_state
            rng.setstate((version, tuple(internal), cached))
    for step in range(state["sampler"] + 1, end + 1):
        batch = sum(rng.randrange(10) for rng in rngs)
        state["batches"].append([step, batch])
        state["optimizer"] += batch
        state["model"] += state["optimizer"]
        state["ema"] = state["ema"] * 0.5 + state["model"] * 0.5
        state["scheduler"] = state["sampler"] = step
    state["rng"] = [rng.getstate() for rng in rngs]
    return state


def _inspect(path):
    state = json.loads(path.read_text())
    return {"device": "cpu", **{key: key in state for key in
            ("model", "ema", "optimizer", "scheduler", "sampler")},
            "rng": [{"rank": rank} for rank, _ in enumerate(state["rng"])]}


def test_structured_fullstate_resume_and_partial_publication(tmp_path):
    path = tmp_path / "checkpoint.pt"
    state = _run(3)
    path.write_text(json.dumps(state))
    store = tmp_path / "store"

    def publish():
        manifest = {"version": 1, "world_size": 2, "layout": "consolidated_fullstate",
                    "fullstate": {"path": path.name, "sha256": file_sha256(path)}}
        return publish_fullstate(tmp_path, store, manifest, inspector=_inspect)

    pointer = publish()
    checkpoint = store / pointer["generation"] / path.name
    assert _run(7, json.loads(checkpoint.read_text())) == _run(7)
    state["rng"].pop()
    path.write_text(json.dumps(state))
    with pytest.raises(ValueError, match="RNG"):
        publish()
    assert json.loads((store / "current.json").read_text()) == pointer
    assert checkpoint.is_file()


def test_directory_durability_independent_of_mount(tmp_path):
    source, mount = tmp_path / "source", tmp_path / "mount"
    shard = source / "rank-0" / "part-0.npz"
    shard.parent.mkdir(parents=True)
    shard.write_bytes(b"good")
    shutil.copytree(source, mount)
    manifest = DirectoryManifest.capture(source)
    assert manifest.shard_count == 1
    durability = verify_directory_durability(source, manifest, mount=mount)
    assert durability == {"local_verified": True, "mount_verified": True,
                          "remote_verified": "unknown"}
    assert not allows_artifact_cleanup(durability)
    verified = verify_directory_durability(
        source, manifest, mount=mount,
        verify_remote=lambda digest, timeout: digest == manifest.root_sha256)
    assert allows_artifact_cleanup(verified)
    (mount / shard.relative_to(source)).write_bytes(b"bad")
    with pytest.raises(ValueError, match="SHA256"):
        manifest.verify(mount)


def test_directory_timeout_is_unknown(tmp_path, monkeypatch):
    (tmp_path / "shard").touch()
    event = threading.Event()
    real = file_sha256

    def blocked(path):
        event.wait(5)
        return real(path)

    monkeypatch.setattr("looplab.core.artifact_manifest.file_sha256", blocked)
    try:
        with pytest.raises(TimeoutError, match="UNKNOWN"):
            DirectoryManifest.capture(tmp_path, timeout=0.05)
    finally:
        event.set()
