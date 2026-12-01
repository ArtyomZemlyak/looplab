"""Acceptance tests for the unified Experiment Config & Lineage SSOT Index (OPEN-86-13)."""
from __future__ import annotations

import hashlib
import json

from typer.testing import CliRunner

from looplab.cli import app
from looplab.events.eventstore import EventStore
from looplab.events.invalidation import node_evidence, revoke_evidence
from looplab.harness.attempt_import import ingest_attempt
from looplab.harness.config_ssot import build_config_ssot_index, query_config_ssot


def _make_native_run(
    root, name: str, *, dataset: str, split: str, nodes: list[tuple[list[str], dict, float]]
):
    run_dir = root / name
    run_dir.mkdir(parents=True)
    (run_dir / "task.snapshot.json").write_text(json.dumps({
        "name": dataset,
        "dataset": dataset,
        "split": split,
        "metric": "ndcg_at_10",
        "direction": "max",
    }), encoding="utf-8")
    store = EventStore(run_dir / "events.jsonl")
    store.append("run_started", {"direction": "max", "run_id": name, "metric_name": "ndcg_at_10"})
    for idx, (concepts, params, score) in enumerate(nodes):
        store.append("node_created", {
            "node_id": idx,
            "idea": {"operator": "draft", "concepts": concepts, "params": params},
            "code": "",
            "files": {},
            "operator": "draft",
            "parent_ids": [],
        })
        store.append("node_evaluated", {"node_id": idx, "metric": score})
    return run_dir, store


def test_ssot_query_joins_native_and_imported_runs_and_never_offers_invalidated_run_as_valid_prior(
        tmp_path):
    runs_root = tmp_path / "runs"

    # Native run on protocol A (dataset=events-v1, split=chrono-holdout):
    # node 0 (score 0.42, later INVALIDATED due to leakage) and node 1 (score 0.31, valid).
    run_a, store_a = _make_native_run(
        runs_root,
        "native-chrono",
        dataset="events-v1",
        split="chrono-holdout",
        nodes=[
            (["architecture/dual-encoder-v2", "feature/seq_clock", "feature/pop_prior"], {"lr": 1e-4}, 0.42),
            (["architecture/dual-encoder-v2", "feature/seq_clock"], {"lr": 3e-4}, 0.31),
        ],
    )
    revoke_evidence(store_a, node_evidence(0, 0), "future timestamp leakage in pop_prior")

    # Imported external attempt on the SAME protocol A with verified artifact and higher score 0.35.
    art_file = tmp_path / "weights.bin"
    art_file.write_bytes(b"verified-weights-payload")
    art_sha = hashlib.sha256(art_file.read_bytes()).hexdigest()
    imp_manifest = tmp_path / "imported_a.json"
    imp_manifest.write_text(json.dumps({
        "version": 1,
        "attempt_id": "ext-dual-enc-fast",
        "exit_code": 0,
        "gpu_hours": 1.25,
        "artifacts": [{"path": "weights.bin", "sha256": art_sha}],
        "metrics": {"ndcg_at_10": 0.35},
        "config": {
            "architecture": "dual-encoder-v2",
            "dataset": "events-v1",
            "split": "chrono-holdout",
            "metric_name": "ndcg_at_10",
            "direction": "max",
            "features": ["seq_clock", "hard_negatives"],
            "lr": 2e-4,
            "report_ref": "doc-ext-01",
        },
    }), encoding="utf-8")
    ingest_attempt(imp_manifest, run_a, apply=True)

    # Second native run with the SAME architecture name ("dual-encoder-v2") on an INCOMPARABLE
    # protocol B (different split="random-dev") — must never merge or supersede protocol A!
    _make_native_run(
        runs_root,
        "native-random-split",
        dataset="events-v1",
        split="random-dev",
        nodes=[
            (["architecture/dual-encoder-v2", "feature/seq_clock"], {"lr": 3e-4}, 0.89),
        ],
    )

    index = build_config_ssot_index(runs_root)
    all_arch = query_config_ssot(index, architecture="dual-encoder-v2")
    assert all_arch["match_count"] == 4
    modes = {row["source_mode"] for row in all_arch["matches"]}
    assert modes == {"native", "imported"}

    # Protocol A digest comes from the imported leader (0.35 > 0.31; 0.42 is INVALIDATED).
    imported_row = next(r for r in all_arch["matches"] if r["source_mode"] == "imported")
    proto_a = imported_row["protocol_digest"]
    assert proto_a is not None

    scoped = query_config_ssot(
        index,
        architecture="dual-encoder-v2",
        protocol_digest=proto_a,
        candidate_factors={
            "architecture": "dual-encoder-v2",
            "dataset": "events-v1",
            "features": ["seq_clock"],
            "lr": 3e-4,
            "evaluator_digest": "chrono-holdout",
        },
    )
    by_id = {row["entry_id"]: row for row in scoped["matches"]}
    assert by_id["native:native-chrono:node:0:0"]["status"] == "INVALIDATED"
    assert by_id["native:native-chrono:node:0:0"]["valid_prior"] is False
    assert by_id["native:native-chrono:node:1:0"]["status"] == "SUPERSEDED"
    assert by_id["imported:native-chrono:ext-dual-enc-fast"]["status"] == "VALID"
    assert by_id["native:native-random-split:node:0:0"]["comparability"] == "incomparable_protocol"

    # Valid priors for protocol A contain ONLY protocol-comparable VALID/SUPERSEDED rows,
    # NEVER the invalidated 0.42 node and NEVER the 0.89 random-split run!
    prior_ids = {row["entry_id"] for row in scoped["valid_priors"]}
    assert prior_ids == {
        "imported:native-chrono:ext-dual-enc-fast",
        "native:native-chrono:node:1:0",
    }
    assert len(scoped["invalidated_matches"]) == 1
    assert scoped["proposal_verdict"] == "duplicate_blocked"

    # Adding a genuinely new factor unlocks the proposal check.
    differentiated = query_config_ssot(
        index,
        architecture="dual-encoder-v2",
        protocol_digest=proto_a,
        candidate_factors={
            "architecture": "dual-encoder-v2",
            "dataset": "events-v1",
            "features": ["seq_clock"],
            "lr": 3e-4,
            "evaluator_digest": "chrono-holdout",
        },
        new_factors={"curriculum_stage": "two-pass"},
    )
    assert differentiated["proposal_verdict"] == "differentiated_allowed"

    # CLI surface returns the same structured JSON cleanly.
    cli_res = CliRunner().invoke(
        app, ["config-ssot", str(runs_root), "--architecture", "dual-encoder-v2", "--feature", "hard_negatives"]
    )
    assert cli_res.exit_code == 0, cli_res.output
    cli_payload = json.loads(cli_res.output)
    assert cli_payload["match_count"] == 1
    assert cli_payload["matches"][0]["entry_id"] == "imported:native-chrono:ext-dual-enc-fast"
