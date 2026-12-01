import copy
import hashlib

import pytest

from looplab.core.artifact_manifest import publish_fullstate, validate_ddp_manifest


def _file(root, name, rank=None):
    (root / name).write_bytes(name.encode())
    row = {"path": name, "sha256": hashlib.sha256(name.encode()).hexdigest()}
    return {**row, "rank": rank} if rank is not None else row


def _manifest(root):
    weights = _file(root, "weights", 0)
    return {"version": 1, "layout": "consolidated", "world_size": 4,
            "weights": [weights], "weights_sha256": weights["sha256"],
            "fullstate": {"optimizer": _file(root, "optimizer"),
                          "scheduler": _file(root, "scheduler"),
                          "rng": [_file(root, f"rng-{rank}", rank) for rank in range(4)]}}


def test_consolidated_world_size_four_manifest_passes_on_complete_keys_and_rejects_wrong_weights_sha(
        tmp_path):
    manifest = _manifest(tmp_path)
    assert validate_ddp_manifest(tmp_path, manifest, fullstate=True) == manifest
    manifest["weights_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="weights SHA256"):
        validate_ddp_manifest(tmp_path, manifest, fullstate=True)


def test_failed_or_partial_fullstate_publish_preserves_previous_verified_checkpoint_and_rank_rng(
        tmp_path):
    manifest = _manifest(tmp_path)
    store = tmp_path / "store"
    pointer = publish_fullstate(tmp_path, store, manifest)
    old = (store / "current.json").read_bytes()
    partial = copy.deepcopy(manifest)
    partial["fullstate"]["rng"].pop()
    with pytest.raises(ValueError, match="RNG"):
        publish_fullstate(tmp_path, store, partial)
    assert (store / "current.json").read_bytes() == old
    assert validate_ddp_manifest(store / pointer["generation"], manifest, fullstate=True)


def test_rank_rng_cannot_alias_another_ranks_file(tmp_path):
    manifest = _manifest(tmp_path)
    rng = manifest["fullstate"]["rng"]
    rng[3] = {**rng[0], "rank": 3}
    with pytest.raises(ValueError, match="distinct files"):
        validate_ddp_manifest(tmp_path, manifest, fullstate=True)
