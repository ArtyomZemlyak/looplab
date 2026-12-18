"""LoopLab v2.1 regression tests. All hardware and remote transports are simulated."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
import sqlite3
import subprocess
import threading
import tracemalloc
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from looplab.protocol import dto as d
from looplab.protocol.commands import decode_value, LessonPayload, VerdictPayload
from looplab.protocol.errors import ProtocolError
from looplab.runtime.workspace import (
    snapshot_tree, snapshot_workspace, materialize_workspace, project_skill_files, git_provenance,
)
from looplab.runtime.acceptance import evaluate_gate_receipt, SchemaReadbackVerifier
from looplab.clients import cli, guide
from looplab.clients.sdk import Reply
from looplab.adapters.agents.exec_backend import project_skill_hint
from looplab.adapters.isolation.protected_vault import ProtectedSigner, ProtectedVault
from looplab.packs.trust.stats import holm_bonferroni, p_value, paired_p_value
from looplab.packs.trust.alpha_spending import AlphaSpendingLedger
from looplab.packs.upstream.checkpoints import (
    register_external, verify_external, ExternalArtifactPin, DURABILITY_LEVELS,
)
from looplab.runtime.lineage import (
    project_lineage, compute_blast_radius,
    annotate_graph, dag_layout, svg_dag, DEFECT_STAGES,
)
from looplab.adapters.compute.accelerators import GPUTelemetry
from looplab.core.meter import build_meter, gpu_accounting
from looplab.adapters.delivery.confluence_plugin import (
    ConfluenceDataCenterREST, Page, publication_action_marker,
)


def run_cli(args, client=None) -> tuple[int, str]:
    output = StringIO()
    result = cli.main(args, client=client, stdout=output)
    return result, output.getvalue()


def git(root, *args) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args],
        capture_output=True, text=True, timeout=10, check=True,
    ).stdout.strip()


def test_git_workspace_and_dirty_refusal(tmp_path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-q")
    git(source, "config", "user.name", "Test")
    git(source, "config", "user.email", "test@example.invalid")
    (source / "source.txt").write_text("one")
    git(source, "add", "source.txt")
    git(source, "commit", "-qm", "base")
    head = git(source, "rev-parse", "HEAD")
    result = snapshot_workspace(source, tmp_path / "copy", forbid_dirty_git=True)
    assert result.git_head_sha == head
    assert result.git_branch == git(source, "branch", "--show-current")
    assert result.git_dirty is False
    assert result.source_digest == snapshot_tree(source, tmp_path / "copy2")
    (source / "source.txt").write_text("two")
    assert git_provenance(source)["git_dirty"] is True
    with pytest.raises(ProtocolError):
        snapshot_tree(source, tmp_path / "rejected", forbid_dirty_git=True)
    assert not (tmp_path / "rejected").exists()
    private = materialize_workspace(source, "observed", root=tmp_path / "private")
    assert private.git_dirty is True
    assert private.git_head_sha == head


def test_non_git_and_legacy_workspace(tmp_path) -> None:
    source = tmp_path / "workspace"
    source.mkdir()
    row = snapshot_workspace(source, tmp_path / "out")
    assert row.git_head_sha is row.git_branch is row.git_dirty is None
    assert decode_value(d.WorkspaceSnapshot, {"source_digest": "a"}).git_dirty is None


def test_git_timeout_is_unknown(tmp_path, monkeypatch) -> None:
    (tmp_path / ".git").mkdir()
    import looplab.runtime.workspace as workspace

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(workspace, "_git", timeout)
    assert git_provenance(tmp_path)["git_dirty"] is None


@pytest.fixture
def skill_workspace(tmp_path) -> object:
    root = tmp_path / "project"
    path = root / ".looplab" / "skills" / "looplab-freehand"
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(
        "---\nname: Project guide\ndescription: Reference only\nroles: [reviewer, analyst]\n---\nBody\n",
        encoding="utf-8",
    )
    (path / "data.json").write_text('{"value":1}')
    (path / "ignored.py").write_text("raise RuntimeError('must not run')")
    for directory in ("worktrees", "state", "cas"):
        item = root / ".looplab" / directory
        item.mkdir()
        (item / "private").write_text("excluded")
    return root


def test_skill_snapshot_and_non_shadowing(skill_workspace, tmp_path) -> None:
    target = tmp_path / "copy"
    digest = snapshot_tree(skill_workspace, target)
    files = project_skill_files(target)
    assert len(files) == 2
    assert all(name.endswith((".md", ".json")) for name in files)
    assert not (target / ".looplab" / "state").exists()
    assert not (target / ".looplab" / "worktrees").exists()
    assert not (target / ".looplab" / "cas").exists()
    skills = guide.discover_skills(target)
    assert "project/looplab-freehand" in skills
    assert "LoopLab FreeHand guide" in skills["looplab-freehand"]["content"]
    assert skills["project/looplab-freehand"]["name"] == "Project guide"
    assert list(guide.discover_skills(target, role="other")) == ["looplab-freehand"]
    path = skill_workspace / ".looplab/skills/looplab-freehand/data.json"
    path.write_text("{}")
    assert snapshot_tree(skill_workspace, tmp_path / "new") != digest


def test_skill_cli_and_agent_hint(skill_workspace) -> None:
    code, raw = run_cli(["guide", "--workspace", str(skill_workspace), "--role", "analyst", "--json"])
    assert code == 0
    records = json.loads(raw)["skills"]
    record_ids = {item["id"] for item in records}
    assert {"looplab-freehand", "project/looplab-freehand"} <= record_ids
    assert "builtin/compute-topologies" not in record_ids
    assert all("content" not in item and len(item["sha256"]) == 64 for item in records)
    hint = project_skill_hint(records)
    assert "project/looplab-freehand" in hint
    assert "Reference only" not in hint
    code, text = run_cli(["guide", "--workspace", str(skill_workspace),
                           "--skill", "project/looplab-freehand"])
    assert code == 0 and text.endswith("Body\n")
    assert run_cli(["guide", "--workspace", str(skill_workspace), "--skill", "../outside"])[0] != 0
    with pytest.raises(ValueError):
        project_skill_hint([{"id": "../escape", "sha256": "a" * 64}])


@pytest.mark.parametrize("component", ["file", "directory", "root"])
def test_skill_symlinks_rejected(skill_workspace, tmp_path, component) -> None:
    root = skill_workspace / ".looplab/skills"
    if component == "file":
        (root / "looplab-freehand/link.md").symlink_to(tmp_path / "outside")
    elif component == "directory":
        (root / "bad").symlink_to(tmp_path, target_is_directory=True)
    else:
        root.rename(skill_workspace / "real")
        root.symlink_to(skill_workspace / "real", target_is_directory=True)
    with pytest.raises(ProtocolError):
        snapshot_tree(skill_workspace, tmp_path / "snapshot")


@pytest.mark.parametrize("count,size", [(1, 65537), (5, 60000)])
def test_skill_limits(skill_workspace, tmp_path, count, size) -> None:
    directory = skill_workspace / ".looplab/skills/looplab-freehand"
    for index in range(count):
        (directory / f"{index}.md").write_bytes(b"x" * size)
    with pytest.raises(ProtocolError):
        snapshot_tree(skill_workspace, tmp_path / "snapshot")


def gate(checks) -> dict:
    return {"required_check_ids": ["one", "two"], "computed_checks": checks,
            "overall_pass": True, "input_digest": "i"}


@pytest.mark.parametrize("checks", [
    {"one": "PASS"},
    {"one": "PASS", "two": "UNKNOWN"},
    {"one": "PASS", "two": "FAIL"},
    {"one": "PASS", "two": "PASS", "extra": "PASS"},
    {"one": "PASS", "two": {"status": "NOT_MEASURED"}},
])
def test_gate_fail_closed(checks) -> None:
    receipt = gate(checks)
    assert evaluate_gate_receipt(receipt, ["one", "two"])["overall_pass"] is False
    envelope = d.TaskEnvelope("o", "i", 1, "looplab.gate_receipt/v1", {
        "required_check_ids": ["one", "two"],
    })
    obligation = d.Obligation("o", "n", "s", "gate", envelope)
    result = SchemaReadbackVerifier(None, d.AccessContext("a", "n"))(obligation, receipt)
    assert not result.accepted
    assert result.payload["overall_pass"] is False


def test_gate_ignores_claimed_summary_and_requires_frozen_set() -> None:
    row = gate({"one": {"status": "PASS"}, "two": "PASS"})
    row["overall_pass"] = False
    assert evaluate_gate_receipt(row, ["one", "two"])["overall_pass"]
    assert not evaluate_gate_receipt(row, ["one", "two", "three"])["overall_pass"]
    for required in ([], ["one", "one"], [""]):
        with pytest.raises(ValueError):
            evaluate_gate_receipt({**row, "required_check_ids": required})


def test_holm_and_two_sided_probabilities() -> None:
    adjusted, flags = holm_bonferroni([0.04, 0.01, 0.03])
    assert adjusted == pytest.approx((0.06, 0.03, 0.06))
    assert flags == (False, True, False)
    assert holm_bonferroni([0, 0.025])[1] == (True, True)
    assert p_value(0) == 1
    assert p_value(1.96) == pytest.approx(0.0499958, abs=1e-6)
    assert p_value(-1.96) == p_value(1.96)
    assert paired_p_value([1, 2, 3], [1, 2, 3]) == 1


@pytest.mark.parametrize("values", [[], [float("nan")], [float("inf")], [-1], [1.01], [True]])
def test_holm_invalid(values) -> None:
    with pytest.raises(ValueError):
        holm_bonferroni(values)


def vault_fixture(tmp_path, *, vector=False, ledger=False, precheck=None) -> tuple:
    predictions = d.canonical_json({"arms": [{"arm_id": "control"}, {"arm_id": "candidate"}]})
    actor = d.AccessContext("owner", "ns", "session", "owner")
    binding = d.ProtectedBinding(
        "ns", "study", 1, "store", "attempt", "c" * 64, "a" * 64, "b" * 64,
        "slot", "ticket", d.InferentialTier.FINAL_LOCKBOX, sha256(predictions).hexdigest(),
        required_check_ids=("quality", "coverage", "limits") if vector else (),
        primary_check_ids=("quality", "coverage") if vector else (),
        ordered_arm_sequence=("control", "candidate") if vector else (),
    )
    alpha = None
    if ledger:
        alpha = AlphaSpendingLedger(tmp_path / "alpha.sqlite", "family")
        alpha.register_release(d.DatasetRelease("development", "d" * 64, "m1"), "development", ["d"])
        alpha.register_release(d.DatasetRelease("locked", "a" * 64, "m2"), "lockbox", ["l"])
    vault = ProtectedVault(
        tmp_path / "vault.sqlite", ProtectedSigner(b"k" * 32),
        registered=lambda _: True, authorize=lambda *_: True, create=True,
        alpha_ledger=alpha, pre_burn_check=precheck,
    )
    admission = vault.admit(actor, binding, prediction_digest=binding.prediction_digest,
                            allowed_slots=("slot",))
    return vault, actor, admission, predictions


def ticket_state(vault) -> str:
    with sqlite3.connect(vault.path) as db:
        return db.execute("SELECT state FROM protected_tickets WHERE ticket='ticket'").fetchone()[0]


def vector_result(*, p=0.001, guard="PASS", sequence=None) -> dict:
    return {
        "required_check_ids": ["quality", "coverage", "limits"],
        "ordered_arm_sequence": sequence if sequence is not None else ["control", "candidate"],
        "primary": {
            "quality": {"score": 0.8, "p_value": p},
            "coverage": {"score": 0.7, "p_value": 0.002},
        },
        "guardrails": {"limits": guard},
        "overall_pass": True,
    }


@pytest.mark.parametrize("mode", ["false", "exception", "none"])
def test_vault_preburn_validation_is_recoverable(tmp_path, mode) -> None:
    vault, actor, admission, predictions = vault_fixture(tmp_path, vector=True, ledger=True)
    scorer = Mock()

    def check(*args):
        if mode == "exception":
            raise OSError("input unavailable")
        return False if mode == "false" else None

    with pytest.raises((OSError, ValueError)):
        vault.score(actor, admission, predictions, scorer, pre_burn_check=check)
    assert ticket_state(vault) == "MINTED"
    assert vault.alpha_ledger.lockbox_view().state == "SEALED"
    scorer.assert_not_called()
    vault.score(actor, admission, predictions, lambda *_: d.canonical_json(vector_result()),
                pre_burn_check=lambda *_: True)
    assert ticket_state(vault) == "SCORED"


def test_vault_rejects_arm_reordering_before_burn(tmp_path) -> None:
    vault, actor, admission, predictions = vault_fixture(tmp_path, vector=True)
    with pytest.raises(ValueError):
        vault.score(actor, admission, predictions, lambda *_: b"bad",
                    ordered_arm_sequence=("candidate", "control"))
    assert ticket_state(vault) == "MINTED"
    with pytest.raises(ValueError):
        vault.admit(actor, admission.binding, prediction_digest=admission.binding.prediction_digest,
                    allowed_slots=("slot",), ordered_arm_sequence=("candidate", "control"))


@pytest.mark.parametrize("guard,p,expected", [
    ("PASS", 0.001, True), ("PASS", 0.8, False), ("FAIL", 0.001, False), ("UNKNOWN", 0.001, False),
])
@pytest.mark.parametrize("with_ledger", [False, True])
def test_vector_score_scientific_loss_is_terminal(tmp_path, guard, p, expected, with_ledger) -> None:
    vault, actor, admission, predictions = vault_fixture(tmp_path, vector=True, ledger=with_ledger)

    def score(*args):
        assert ticket_state(vault) == "PRE_READ_BURNED"
        return d.canonical_json(vector_result(p=p, guard=guard))

    vault.score(actor, admission, predictions, score)
    assert ticket_state(vault) == "SCORED"
    output = []

    def store(raw):
        output.append(json.loads(raw))
        return d.ArtifactRef(sha256(raw).hexdigest())

    vault.disclose(actor, admission.binding, store)
    result = output[0]
    assert result["overall_pass"] is expected
    details = result["details"]
    assert set(details["computed_checks"]) == set(details["required_check_ids"])
    assert details["overall_pass"] is expected
    if with_ledger:
        assert result["rejected"] is expected
        assert float(vault.alpha_ledger.published_budget().lockbox_spent) == 0.025
    with pytest.raises(ProtocolError):
        vault.score(actor, admission, predictions, score)
    assert ticket_state(vault) == "SCORED"


@pytest.mark.parametrize("problem", ["reader", "missing", "order", "malformed"])
def test_post_disclosure_failure_never_unburns(tmp_path, problem) -> None:
    vault, actor, admission, predictions = vault_fixture(tmp_path, vector=True, ledger=True)

    def reader(*args):
        if problem == "reader":
            raise OSError("technical failure")
        if problem == "malformed":
            return b"not-json"
        row = vector_result()
        if problem == "order":
            row["ordered_arm_sequence"].reverse()
        if problem == "missing":
            row["guardrails"] = {}
        return d.canonical_json(row)

    with pytest.raises((OSError, ValueError)):
        vault.score(actor, admission, predictions, reader)
    assert ticket_state(vault) == "OUTCOME_UNKNOWN"
    assert vault.alpha_ledger.lockbox_view().slots[0].state == "OUTCOME_UNKNOWN"
    result = disclose_json(vault, actor, admission.binding)
    assert result["outcome"] == "OUTCOME_UNKNOWN"
    assert result["rejected"] is None
    with pytest.raises(ProtocolError):
        vault.score(actor, admission, predictions, reader)


def test_legacy_scalar_vault_bytes_preserved(tmp_path) -> None:
    vault, actor, admission, predictions = vault_fixture(tmp_path)
    raw = b"legacy scalar bytes"
    vault.score(actor, admission, predictions, lambda *_: raw)
    seen = []

    def store(data):
        seen.append(data)
        return d.ArtifactRef(sha256(data).hexdigest())

    vault.disclose(actor, admission.binding, store)
    assert seen == [raw]
    assert ticket_state(vault) == "SCORED"


def test_external_pin_streaming_no_cas_copy(tmp_path) -> None:
    path = tmp_path / "external.bin"
    with path.open("wb") as stream:
        stream.truncate(80 * 1024**2)
    before = set(tmp_path.iterdir())
    own_tracer = not tracemalloc.is_tracing()
    if own_tracer:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        start = tracemalloc.get_traced_memory()[0]
        pin = register_external(path)
        peak = tracemalloc.get_traced_memory()[1] - start
    finally:
        if own_tracer:
            tracemalloc.stop()
    assert peak < 64 * 1024**2
    assert pin.st_size == 80 * 1024**2
    assert isinstance(pin, ExternalArtifactPin)
    assert set(tmp_path.iterdir()) == before
    assert not (tmp_path / ".looplab").exists()
    assert verify_external(pin)["verified"]
    path.unlink()
    assert verify_external(pin)["status"] == "EXTERNAL_OBJECT_MISSING"


def test_external_pin_identity_durability_and_symlink(tmp_path) -> None:
    path = tmp_path / "checkpoint"
    path.write_bytes(b"content")
    for level in DURABILITY_LEVELS:
        pin = register_external(path, durability=level)
        assert pin.durability == level
    assert pin.sha256 == sha256(b"content").hexdigest()
    assert not verify_external(replace(pin, sha256="0" * 64))["verified"]
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(ValueError):
        register_external(link)
    with pytest.raises(ValueError):
        register_external(tmp_path)
    with pytest.raises(ValueError):
        register_external(path, durability="UNPROVEN")
    path.write_bytes(b"replacement")
    assert verify_external(pin)["status"] == "EXTERNAL_OBJECT_CHANGED"


def lineage_fixture() -> d.AuthoritySnapshot:
    study = d.Study("study", "ns", "domain", "task")
    contract = d.EvalContract("contract", "x", "release", "quality")
    experiments = tuple(
        d.Experiment(key, "study", key, contract, 1, control_exp_id="base" if key == "comparison" else None)
        for key in ("base", "second", "combined", "comparison", "consumer", "other", "legacy")
    )

    def attempt(key, **kwargs):
        return d.Attempt(key, key, "study", 1, 1, "digest" if key != "legacy" else "", "config",
                         state=d.AttemptState.SUCCEEDED,
                         measurement_validity=d.MeasurementValidity.VALID_OBSERVED,
                         metrics={"quality": 0.1 if key == "base" else 0.3},
                         evidence_refs=("evidence-" + key,), **kwargs)

    attempts = (
        attempt("base", artifact_refs=(d.ArtifactRef("e" * 64),), device_hours_spent=2.5),
        attempt("second"), attempt("combined", parent_attempt_ids=("base", "second")),
        attempt("comparison"), attempt("consumer"), attempt("other"), attempt("legacy"),
    )
    stage = d.StageRun("consumer", "eval", 1, "eval", "i",
                       spec=d.StageSpec("eval", "eval", inputs={"model": {"sha256": "e" * 64}}))
    return d.AuthoritySnapshot(
        namespace_id="ns",
        studies=(study,), experiments=experiments, attempts=attempts, stages=(stage,),
    )


@pytest.mark.parametrize("decision", ["GO", "KILL"])
@pytest.mark.parametrize("impl", ["DEFECTIVE_IMPL", "INERT_PATH", "LEAKAGE_DETECTED", "NOT_CHECKED"])
def test_defective_implementation_cannot_decide_hypothesis(decision, impl) -> None:
    with pytest.raises(ValueError):
        decode_value(VerdictPayload, {
            "attempt_id": "a", "scientific_assessment": decision,
            "implementation_assessment": impl, "summary": "evidence", "evidence_refs": ["e"],
        })


def test_legacy_lesson_cannot_override_authority() -> None:
    with pytest.raises(ValueError):
        decode_value(LessonPayload, {
            "lesson_id": "fake", "direction_assessment": "SUPPORTED",
            "implementation_status": "VALID_IMPL", "evidence_refs": ["e"],
            "applicability_scope": {"looplab_branch": {"decision": "GO"}},
        })
    assert not hasattr(d, "BranchVerdict")
    assert not hasattr(d, "BranchDecision")
    assert not hasattr(d, "VerdictScope")
    assert "STACK" not in d.ScientificAssessment.__members__
    assert "PIVOT" not in d.ScientificAssessment.__members__


def test_clean_hypothesis_kill_and_multi_parent() -> None:
    snapshot = lineage_fixture()
    attempts = tuple(
        replace(row, scientific_assessment=d.ScientificAssessment.KILL,
                implementation_assessment=d.ImplementationAssessment.CLEAN)
        if row.attempt_id == "combined" else row for row in snapshot.attempts
    )
    graph = project_lineage(replace(snapshot, attempts=attempts))
    edges = {(e["from"], e["to"], e["type"]) for e in graph["edges"]}
    assert ("base", "combined", "stack") in edges
    assert ("second", "combined", "stack") in edges
    assert ("base", "comparison", "compared_to") in edges
    assert ("base", "artifact:" + "e" * 64, "produces") in edges
    assert ("artifact:" + "e" * 64, "consumer", "uses_artifact") in edges
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert nodes["comparison"]["metric_delta"] == pytest.approx(0.2)
    assert nodes["combined"]["verdict"] == "KILL"
    assert nodes["base"]["gpu_hours"] == 2.5


@pytest.mark.parametrize("stage", DEFECT_STAGES)
def test_blast_radius_all_stages(stage) -> None:
    snapshot = lineage_fixture()
    original = d.content_digest(snapshot)
    graph = project_lineage(snapshot)
    result = compute_blast_radius("base", stage, graph)
    assert result["base"]["classification"] == "CONFIRMED_AFFECTED"
    assert result["other"]["classification"] == "UNAFFECTED"
    assert result["legacy"]["classification"] == "UNAFFECTED"
    if stage == "train_data":
        assert result["base"]["action"] == "RETRAIN_REQUIRED"
        assert result["comparison"]["action"] == "REVIEW_REQUIRED"
        assert result["consumer"]["classification"] == "CONFIRMED_AFFECTED"
        assert result["combined"]["classification"] == "CONFIRMED_AFFECTED"
    if stage == "metric_code":
        assert result["base"]["action"] == "RECOMPUTE_METRICS_ONLY"
        assert result["consumer"]["classification"] == "UNAFFECTED"
    if stage == "report":
        assert result["base"]["action"] == "REPORT_ONLY"
        assert result["comparison"]["classification"] == "UNAFFECTED"
    else:
        assert result["comparison"]["classification"] == "POTENTIALLY_AFFECTED"
    assert d.content_digest(snapshot) == original


def test_blast_radius_cycle_and_svg_xss() -> None:
    graph = project_lineage(lineage_fixture())
    graph["nodes"][0]["label"] = '<script>alert("x")</script>'
    graph["edges"].append({"from": "combined", "to": "base", "type": "derived_from"})
    assert compute_blast_radius("base", "train_data", graph)["combined"]
    layout = dag_layout(graph)
    assert any(row["review"] == "REVIEW_REQUIRED" for row in layout["nodes"])
    svg = svg_dag(annotate_graph(graph, "base", "metric_code"))
    assert "<svg" in svg and "<script>" not in svg and "&lt;script&gt;" in svg
    with pytest.raises(ValueError):
        compute_blast_radius("missing", "train_data", graph)
    with pytest.raises(ValueError):
        compute_blast_radius("base", "unsupported", graph)


def test_cli_branch_flags_and_verdict() -> None:
    parser = cli._parser()
    for args in (
        ["submit", "s", "--from", "a", "--from", "b", "--vs", "c", "--hyp", "h", "--cmd", "true"],
        ["run", "--study-id", "s", "--from", "a", "--from", "b", "--vs", "c", "--hyp", "h"],
        ["wrap", "--study-id", "s", "--from", "a", "--from", "b", "--vs", "c", "--hyp", "h", "--", "true"],
    ):
        assert cli._branch_options(parser.parse_args(args)) == {
            "parent_attempt_ids": ["a", "b"], "compared_to": ["c"], "hypothesis_id": "h",
        }
    client = Mock()
    client.status.return_value = d.to_wire(lineage_fixture())
    client.invoke.return_value = Reply(200, {"response": {"ok": True}})
    code, raw = run_cli(["verdict", "base", "--decision", "KILL", "--impl", "INERT_PATH",
                         "--scope", "hypothesis", "--summary", "inactive", "--json"], client)
    assert code != 0
    client.invoke.assert_not_called()
    code, raw = run_cli(["verdict", "base", "--decision", "GO", "--impl", "CLEAN",
                         "--summary", "measured", "--json"], client)
    assert code == 0
    submitted = client.invoke.call_args.args[1]
    assert submitted["kind"] == "verdict"
    assert submitted["payload"]["scientific_assessment"] == "GO"
    assert submitted["payload"]["evidence_refs"] == ["evidence-base"]


def test_knowledge_route_and_svg_dashboard() -> None:
    from fastapi import FastAPI
    from looplab.web.app import _mount_knowledge
    from looplab.web.static_ui import HTML

    app = FastAPI()
    actor = d.AccessContext("viewer", "ns", role="owner")
    app.state.auth = lambda _: actor
    service = SimpleNamespace(status=lambda request, access: lineage_fixture(), knowledge=None)
    _mount_knowledge(app, service)
    endpoint = next(route.endpoint for route in app.routes if route.path == "/api/knowledge")
    request = SimpleNamespace(app=app)
    response = endpoint(request, kind="Lineage", affected_by="base", defect_stage="train_data")
    body = json.loads(response.body)
    assert body["nodes"] and body["edges"]
    assert body["blast_radius"]["base"]["action"] == "RETRAIN_REQUIRED"
    for kind in ("Hypothesis", "Lesson", "Hypotheses", "Lessons"):
        assert json.loads(endpoint(request, kind=kind).body)["items"] == []
    assert "createElementNS" in HTML and "Hypotheses" in HTML and "Lessons" in HTML
    assert "innerHTML" not in HTML


def sample(free=True, sm=0) -> dict:
    return {"id": "device", "sm_util_pct": sm, "mem_util_pct": 5,
            "vram_used_mib": 100, "vram_total_mib": 1000, "power_w": 20, "free": free}


def test_telemetry_ttl_and_idle_continuity() -> None:
    clock = [100.0]
    monitor = GPUTelemetry(clock=lambda: clock[0], ttl_s=10)
    assert monitor.snapshot(refresh=False)["status"] == "UNKNOWN"
    monitor.record([sample()])
    clock[0] += 5
    monitor.record([sample()])
    assert monitor.snapshot(refresh=False)["devices"][0]["free_idle_s"] == 5
    clock[0] += 1
    monitor.record([sample(free=False)])
    assert monitor.snapshot(refresh=False)["devices"][0]["free_idle_s"] == 0
    monitor.record([sample()])
    clock[0] += 11
    stale = monitor.snapshot(refresh=False)
    assert stale["status"] == "UNKNOWN"
    assert stale["devices"][0]["age_s"] == 11
    assert not stale["devices"][0]["free"]
    monitor.record([sample()])
    assert monitor.snapshot(refresh=False)["devices"][0]["free_idle_s"] == 0
    assert not monitor.snapshot(refresh=False, reserved=["device"])["devices"][0]["free"]


def test_telemetry_nonblocking_and_no_gpu(monkeypatch) -> None:
    import looplab.adapters.compute.accelerators as accelerators

    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    query = Mock(side_effect=RuntimeError("hardware must not be queried"))
    monkeypatch.setattr(accelerators, "_query", query)
    assert GPUTelemetry._read() == []
    query.assert_not_called()
    entered, release = threading.Event(), threading.Event()

    def sampler():
        entered.set()
        release.wait(2)
        return [sample()]

    monitor = GPUTelemetry(sampler=sampler)
    try:
        assert monitor.snapshot()["status"] == "UNKNOWN"
        assert entered.wait(1)
        assert monitor.snapshot()["status"] == "UNKNOWN"
    finally:
        release.set()


def test_gpu_accounting_preserves_pending_spend() -> None:
    snapshot = lineage_fixture()
    good = snapshot.attempts[0]
    bad = replace(good, attempt_id="bad", state=d.AttemptState.CRASHED, device_hours_spent=1.5)
    running = replace(good, attempt_id="live", state=d.AttemptState.RUNNING, device_hours_spent=0.5)
    attempts = (good, bad, running)
    accounting = gpu_accounting(attempts)
    assert accounting == {"gpu_hours": 4.5, "useful_gpu_hours": 2.5, "failed_gpu_hours": 1.5}
    meter = build_meter(replace(snapshot, attempts=attempts))
    assert meter["resources"]["gpu_h_spent"] == 4.5
    assert meter["resources"]["failed_gpu_hours"] == 1.5
    assert len(d.canonical_json(meter)) <= 2048


def test_cli_status_telemetry() -> None:
    client = Mock()
    client.invoke.return_value = Reply(200, {"resources": {"useful_gpu_hours": 5, "failed_gpu_hours": 1}})
    client.http.request.return_value = Reply(200, {"status": "OK", "devices": [sample()]})
    for options in (["status"], ["status", "--json"]):
        code, raw = run_cli(options, client)
        data = json.loads(raw)
        assert code == 0
        assert "gpu_telemetry" not in data
        assert data["resources"]["failed_gpu_hours"] == 1
        assert len(raw.encode()) <= 2048
    client.http.request.assert_not_called()
    code, raw = run_cli(["status", "--telemetry", "--json"], client)
    assert code == 0 and json.loads(raw)["gpu_telemetry"]["status"] == "OK"


def test_verify_state_nested_corruption_and_empty(tmp_path) -> None:
    root = tmp_path / "state"
    root.mkdir()
    assert run_cli(["verify-state", "--state-dir", str(root), "--json"])[0] != 0
    for name in ("first.db", "nested/second.sqlite", "a/b/third.sqlite3"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE example (value TEXT)")
    code, raw = run_cli(["verify-state", "--state-dir", str(root), "--json"])
    assert code == 0 and json.loads(raw)["checked"] == 3
    (root / "broken.db").write_bytes(b"broken" * 100)
    code, raw = run_cli(["verify-state", "--state-dir", str(root), "--json"])
    assert code != 0 and not json.loads(raw)["ok"]
    assert json.loads(raw)["count"] == 4


def test_amend_preview_no_mutation_and_apply(tmp_path) -> None:
    client = Mock()
    client.status.return_value = {
        "studies": [{"study_id": "s", "protocol_rev": 4, "driver_term": 2}],
        "revisions": [{
            "study_id": "s", "protocol_rev": 4,
            "budget": {"device_hours_cap": 10, "usd_cap": 3},
            "scientific_policy": "exploratory", "prefetch_depth": 1,
            "eval_contracts": [{"eval_contract_id": "e", "closure_sha256": "c",
                                "release_id": "r", "endpoint": "quality"}],
        }],
    }
    client.invoke.return_value = Reply(200, {"response": {"protocol_rev": 5}})
    path = tmp_path / "update.json"
    path.write_text('{"prefetch_depth":3}')
    args = ["amend", "--study", "s", "--protocol-file", str(path), "--json"]
    code, raw = run_cli(args + ["--preview"], client)
    assert code == 0
    result = json.loads(raw)
    assert result["diff"] == [{"field": "prefetch_depth", "before": 1, "after": 3}]
    assert result["protocol"]["device_hours_cap"] == 10
    assert result["protocol"]["eval_contracts"][0]["endpoint"] == "quality"
    client.invoke.assert_not_called()
    assert run_cli(args, client)[0] == 0
    verb, request = client.invoke.call_args.args
    assert verb == "submit" and request["kind"] == "amend"
    assert request["protocol_rev"] == 4 and request["driver_term"] == 2
    path.write_text('{"unexpected":true}')
    client.invoke.reset_mock()
    assert run_cli(args + ["--preview"], client)[0] != 0
    client.invoke.assert_not_called()


def preview(page_id=None) -> SimpleNamespace:
    return SimpleNamespace(space="LAB", title="Results", expected_parent_id="10", page_id=page_id)


def test_dc_create_readback_after_lost_response(monkeypatch) -> None:
    remote = ConfluenceDataCenterREST("https://example.invalid/wiki", "Bearer test")
    key = d.ActionKey("create")
    page = Page("20", "LAB", "Results", "1", "<p>text</p>", "10", publication_action_marker(key))
    calls = []
    found = iter([None, page, page])
    monkeypatch.setattr(remote, "find", lambda *args: next(found))

    def request(method, path, body=None):
        calls.append((method, path, body))
        raise TimeoutError("ambiguous")

    monkeypatch.setattr(remote, "_request", request)
    assert remote.write(preview(), "<p>text</p>", None, key) == page
    assert remote.write(preview(), "<p>text</p>", None, key) == page
    assert len(calls) == 1
    assert calls[0][:2] == ("POST", "/content")
    assert calls[0][2]["space"] == {"key": "LAB"}
    assert calls[0][2]["ancestors"] == [{"id": "10"}]
    assert remote.base_url.endswith("/wiki/rest/api")


def test_dc_update_increment_and_conflict(monkeypatch) -> None:
    remote = ConfluenceDataCenterREST("https://example.invalid", "Bearer test")
    key = d.ActionKey("update")
    old = Page("20", "LAB", "Results", "7", "old", "10")
    new = Page("20", "LAB", "Results", "8", "new", "10", publication_action_marker(key))
    pages = iter([old, new])
    monkeypatch.setattr(remote, "get", lambda _: next(pages))
    request = Mock(return_value={"id": "20"})
    monkeypatch.setattr(remote, "_request", request)
    assert remote.write(preview("20"), "new", "7", key) == new
    method, path, body = request.call_args.args
    assert (method, path, body["version"]["number"]) == ("PUT", "/content/20", 8)
    monkeypatch.setattr(remote, "get", lambda _: replace(old, version="9"))
    with pytest.raises(ProtocolError):
        remote.write(preview("20"), "new", "7", key)
    assert request.call_count == 1


def test_dc_ambiguous_write_without_proof_does_not_retry(monkeypatch) -> None:
    remote = ConfluenceDataCenterREST("https://example.invalid", "Bearer test")
    find = Mock(return_value=None)
    request = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(remote, "find", find)
    monkeypatch.setattr(remote, "_request", request)
    with pytest.raises(OSError):
        remote.write(preview(), "content", None, d.ActionKey("lost"))
    assert find.call_count == 2
    assert request.call_count == 1


def test_dc_attachment_download_readback_and_no_duplicate(monkeypatch) -> None:
    remote = ConfluenceDataCenterREST("https://example.invalid", "Bearer test")
    data = b"example attachment"
    rows = iter([None, {"id": "30"}, {"id": "30"}])
    monkeypatch.setattr(remote, "_attachment", lambda *args: next(rows))
    upload = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(remote, "_upload", upload)
    monkeypatch.setattr(remote, "_attachment_digest", lambda *args: sha256(data).hexdigest())
    assert remote.upload_attachment("20", "plot.svg", data)["verified"]
    assert remote.upload_attachment("20", "plot.svg", data)["verified"]
    assert upload.call_count == 1
    assert upload.call_args.args[0] == "/content/20/child/attachment"
    with pytest.raises(ValueError):
        remote.upload_attachment("20", "../plot.svg", data)


def test_dc_real_v1_read_shape(monkeypatch) -> None:
    remote = ConfluenceDataCenterREST("https://example.invalid", "Bearer test")
    request = Mock(return_value={
        "id": "20", "space": {"key": "LAB"}, "title": "Results",
        "ancestors": [{"id": "1"}, {"id": "10"}],
        "version": {"number": 4, "message": "action"},
        "body": {"storage": {"value": "content"}},
    })
    monkeypatch.setattr(remote, "_request", request)
    page = remote.get("20")
    assert page.parent_id == "10"
    assert page.version == "4"
    assert page.storage == "content"
    assert request.call_args.args[1].startswith("/content/20?")
    with pytest.raises(ValueError):
        ConfluenceDataCenterREST("https://user:password@example.invalid", "Bearer test")


def disclose_json(vault, actor, binding) -> dict:
    captured = []

    def store(raw: bytes) -> d.ArtifactRef:
        captured.append(json.loads(raw))
        return d.ArtifactRef(sha256(raw).hexdigest())

    vault.disclose(actor, binding, store)
    assert len(captured) == 1
    return captured[0]


@pytest.mark.parametrize("context", [{}, {"required_check_ids": []}, {"required_check_ids": None}])
def test_gate_rejects_self_declared_checks(context) -> None:
    envelope = d.TaskEnvelope("o", "i", 1, "looplab.gate_receipt/v1", context)
    obligation = d.Obligation("o", "n", "s", "gate", envelope)
    payload = {
        "input_digest": "i", "required_check_ids": ["self"],
        "computed_checks": {"self": "PASS"}, "overall_pass": True,
    }
    assert not SchemaReadbackVerifier(None, d.AccessContext("a", "n"))(obligation, payload).accepted


@pytest.mark.parametrize("digest", [None, "", "wrong"])
def test_gate_requires_exact_digest(digest) -> None:
    envelope = d.TaskEnvelope("o", "i", 1, "looplab.gate_receipt/v1", {"required_check_ids": ["one", "two"]})
    obligation = d.Obligation("o", "n", "s", "gate", envelope)
    payload = gate({"one": "PASS", "two": "PASS"})
    if digest is None:
        payload.pop("input_digest")
    else:
        payload["input_digest"] = digest
    verifier = SchemaReadbackVerifier(None, d.AccessContext("a", "n"))
    assert not verifier(obligation, payload).accepted
    assert verifier(obligation, {**payload, "input_digest": "i"}).accepted


def kernel_fixture() -> object:
    from looplab.core import leases, meter, policy, state_machine
    from looplab.core.service import KernelRules, KernelService

    return KernelService(Mock(), rules=KernelRules(leases, meter, policy, state_machine))


def test_kernel_freezes_gate_ids() -> None:
    service = kernel_fixture()
    snapshot = lineage_fixture()
    attempt = snapshot.attempts[0]
    study = snapshot.studies[0]
    manifest = d.FrozenManifest(
        "gate", "1", "gate", "m", "c", enforcement="blocking",
        blocks=("accelerator_lease_grant",),
        manifest={"output_schema_ref": "looplab.gate_receipt/v1", "required_check_ids": ["a", "b"]},
    )
    service.blades = SimpleNamespace(match=lambda *_: (manifest,))
    revision = d.ProtocolRevision(study.study_id, 1, "m", "a", blade_manifests=(manifest,))
    stage = d.StageRun("base", "fit", 1, "fit", "run", spec=d.StageSpec("fit", "fit", ("true",)))
    gates, blocker = service._blocking_gates(snapshot, study, revision, attempt, (stage,))
    assert blocker
    assert gates[0].envelope.context["required_check_ids"] == ("a", "b")


@pytest.mark.parametrize("with_ledger", [False, True])
@pytest.mark.parametrize("p,expected", [(0.024999, True), (0.025, True), (0.025001, False), (0.03, False)])
def test_final_vector_alpha_is_independent_of_ledger(tmp_path, with_ledger, p, expected) -> None:
    vault, actor, admission, predictions = vault_fixture(tmp_path, vector=True, ledger=with_ledger)
    vault.score(actor, admission, predictions, lambda *_: d.canonical_json(vector_result(p=p)))
    result = disclose_json(vault, actor, admission.binding)
    assert result["overall_pass"] is expected
    assert result["rejected"] is expected
    assert result["details"]["family_alpha"] == pytest.approx(0.025)
    assert result["overall_pass"] == all(
        value == "PASS" for value in result["details"]["computed_checks"].values()
    )


def test_vector_requires_frozen_order(tmp_path) -> None:
    vault, actor, admission, _ = vault_fixture(tmp_path, vector=True)
    binding = replace(admission.binding, ordered_arm_sequence=())
    with pytest.raises(ValueError):
        vault.admit(actor, binding, prediction_digest=binding.prediction_digest, allowed_slots=("slot",))


def test_rational_and_decimal_holm() -> None:
    from decimal import Decimal
    from fractions import Fraction

    adjusted, flags = holm_bonferroni([Fraction(1, 100), Decimal("0.025")], Decimal("0.025"))
    assert adjusted == pytest.approx((0.02, 0.025))
    assert flags == (True, True)
    assert holm_bonferroni([Fraction(1, 3)])[1] == (False,)
    assert holm_bonferroni([Decimal("0.0250000000000000000001")], Decimal("0.025"))[1] == (False,)
    for invalid in (Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), True):
        with pytest.raises(ValueError):
            holm_bonferroni([invalid])


def wave_fixture(tmp_path) -> tuple:
    actor = d.AccessContext("owner", "ns", "session", "owner")
    ledger = AlphaSpendingLedger(tmp_path / "alpha.sqlite", "family")
    ledger.register_release(d.DatasetRelease("development", "d" * 64, "m1"), "development", ["d"])
    ledger.register_release(d.DatasetRelease("wave", "a" * 64, "m2"), "confirmatory", ["a", "b"])
    assert float(ledger.open_wave("w1", "wave", ["left", "right"], ["a", "b"])) == 0.011
    vault = ProtectedVault(
        tmp_path / "vault.sqlite", ProtectedSigner(b"k" * 32),
        registered=lambda _: True, authorize=lambda *_: True, create=True, alpha_ledger=ledger,
    )
    admissions = []
    for name in ("left", "right"):
        raw = name.encode()
        binding = d.ProtectedBinding(
            "ns", "study", 1, "store", name, "c" * 64, "a" * 64, "b" * 64,
            name, "ticket-" + name, d.InferentialTier.CONFIRMATORY_WAVE, sha256(raw).hexdigest(),
            required_check_ids=("quality", "coverage", "limits"),
            primary_check_ids=("quality", "coverage"),
        )
        admission = vault.admit(
            actor, binding, prediction_digest=binding.prediction_digest,
            allowed_slots=("left", "right"), wave_id="w1",
        )
        admissions.append((admission, raw))
    return vault, actor, admissions


@pytest.mark.parametrize("p,expected", [(0.005, True), (0.006, False), (0.03, False)])
def test_wave_holm_once_and_consistent_disclosure(tmp_path, p, expected) -> None:
    vault, actor, admissions = wave_fixture(tmp_path)
    for admission, raw in admissions:
        result = vector_result(p=p, sequence=[])
        result["primary"]["coverage"]["p_value"] = p
        vault.score(actor, admission, raw, lambda *_, result=result: d.canonical_json(result))
    for admission, _ in admissions:
        result = disclose_json(vault, actor, admission.binding)
        details = result["details"]
        assert details["correction"] == "holm_across_arms_iut"
        assert result["p_value"] == pytest.approx(p)
        assert result["overall_pass"] is result["rejected"] is expected
        assert details["overall_pass"] == all(value == "PASS" for value in details["computed_checks"].values())
        assert all(item["rejected"] is expected for item in details["primary"].values())


def test_wave_failure_settles_without_refunding(tmp_path) -> None:
    vault, actor, admissions = wave_fixture(tmp_path)
    first, raw = admissions[0]
    with pytest.raises(OSError):
        vault.score(actor, first, raw, Mock(side_effect=OSError("failure")))
    other, raw = admissions[1]
    vault.score(actor, other, raw, lambda *_: d.canonical_json(vector_result(sequence=[])))
    result = disclose_json(vault, actor, first.binding)
    assert result["outcome"] == "FAILED"
    assert vault.alpha_ledger.wave_view("w1").state == "RELEASED"
    with pytest.raises(ProtocolError):
        vault.score(actor, first, admissions[0][1], Mock())


def test_confirmatory_vector_without_ledger_refused(tmp_path) -> None:
    vault, actor, admission, _ = vault_fixture(tmp_path, vector=True)
    binding = replace(
        admission.binding, tier=d.InferentialTier.CONFIRMATORY_WAVE,
        ordered_arm_sequence=(), release_digest="f" * 64,
    )
    with pytest.raises(ValueError):
        vault.admit(actor, binding, prediction_digest=binding.prediction_digest, allowed_slots=("slot",))


def test_preburn_callback_does_not_hold_sqlite_write_lock(tmp_path) -> None:
    vault, actor, admission, predictions = vault_fixture(tmp_path, vector=True, ledger=True)

    def verify(*args) -> bool:
        with sqlite3.connect(vault.path, timeout=0.1) as db:
            db.execute("BEGIN IMMEDIATE")
            db.rollback()
        return True

    vault.score(
        actor, admission, predictions, lambda *_: d.canonical_json(vector_result()), pre_burn_check=verify,
    )
    assert ticket_state(vault) == "SCORED"


def test_vector_admission_through_kernel_and_disclosure(tmp_path) -> None:
    from datetime import UTC, datetime
    from looplab.protocol import commands as cmd

    service = kernel_fixture()
    actor = d.AccessContext("owner", "ns", "session", "owner")
    study = d.Study("study", "ns", "domain", "task")
    snapshot = d.AuthoritySnapshot(namespace_id="ns", studies=(study,), store_incarnation_id="store")
    time = d.AuthorityTime(datetime.now(UTC), "store")
    key = d.CommandKey("owner", "study", "action")
    contract = d.EvalContract(
        "final", "closure", "locked", "quality",
        inferential_tier=d.InferentialTier.FINAL_LOCKBOX, protected_release_digest="a" * 64,
        required_check_ids=("quality", "coverage", "limits"), primary_check_ids=("quality", "coverage"),
        ordered_arm_sequence=("control", "candidate"),
    )
    predictions = d.canonical_json({"arms": [{"arm_id": "control"}, {"arm_id": "candidate"}]})
    prediction_digest = sha256(predictions).hexdigest()
    stage = d.StageSpec(
        "score", "score", evaluator_ref="contract:final", inputs={"predictions": "artifact:" + prediction_digest},
    )
    payload = cmd.ExperimentPayload(
        "experiment", "attempt", "candidate", "final", "source", "config", (stage,),
        inferential_tier=d.InferentialTier.FINAL_LOCKBOX,
    )
    binding = d.ProtectedBinding(
        "ns", "study", 1, "store", "attempt", d.content_digest(contract), "a" * 64,
        d.content_digest(payload), "slot", "ticket", d.InferentialTier.FINAL_LOCKBOX,
        prediction_digest, contract.required_check_ids, contract.primary_check_ids, contract.ordered_arm_sequence,
    )
    signer = ProtectedSigner(b"s" * 32)
    service._verify_protected = signer.verify
    registered = set()
    vault = ProtectedVault(
        tmp_path / "vault.sqlite", signer, create=True, registered=lambda item: item.lockbox_ticket in registered,
        authorize=lambda *_: True,
    )
    admission = vault.admit(actor, binding, prediction_digest=prediction_digest, allowed_slots=("slot",))
    request = cmd.SubmitExperiment("study", replace(payload, protected_admission=admission))
    _, _, changes, _ = service._admit_protected(request, snapshot, study, contract, actor, time, key)
    assert changes.experiments[0].protected_binding == binding
    registered.add(binding.lockbox_ticket)
    vault.score(actor, admission, predictions, lambda *_: d.canonical_json(vector_result()))
    store = Mock()

    def write(raw: bytes) -> d.ArtifactRef:
        assert json.loads(raw)["overall_pass"] is True
        ref = d.ArtifactRef(sha256(raw).hexdigest())
        store.verify.return_value = d.ArtifactReceipt(ref, len(raw), True)
        return ref

    disclosure = vault.disclose(actor, binding, write)
    service.artifacts = store
    snapshot = replace(snapshot, studies=changes.studies, experiments=changes.experiments)
    _, _, settled, _ = service._disclose(disclosure, snapshot, changes.studies[0], actor, time, key)
    assert settled.experiments[0].disclosed_artifact == disclosure.artifact
    assert not settled.studies[0].unresolved_disclosures


def test_unknown_git_inside_subdirectory_fails_closed(tmp_path, monkeypatch) -> None:
    import looplab.runtime.workspace as workspace

    root = tmp_path / "repo"
    sub = root / "sub"
    sub.mkdir(parents=True)
    (root / ".git").mkdir()
    monkeypatch.setattr(workspace, "_git", Mock(side_effect=subprocess.TimeoutExpired("git", 1)))
    with pytest.raises(ProtocolError):
        snapshot_tree(sub, tmp_path / "refused", forbid_dirty_git=True)
    assert not (tmp_path / "refused").exists()


def test_gitlink_refused_before_materialization(tmp_path, monkeypatch) -> None:
    import looplab.runtime.workspace as workspace

    root = tmp_path / "repository"
    root.mkdir()
    (root / ".git").mkdir()
    monkeypatch.setattr(workspace, "git_provenance", lambda *_: {
        "git_head_sha": "a" * 40, "git_branch": "main", "git_dirty": False,
    })
    monkeypatch.setattr(workspace, "_git", lambda *_args, **_kwargs: b"160000 abc 0\tmodule\0")
    with pytest.raises(ProtocolError):
        snapshot_tree(root, tmp_path / "copy", forbid_dirty_git=True)


def test_git_metadata_does_not_change_source_digest(tmp_path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    (root / "file").write_text("identical")
    git(root, "add", "file")
    git(root, "commit", "-qm", "first")
    first = snapshot_workspace(root, tmp_path / "one")
    git(root, "commit", "--allow-empty", "-qm", "second")
    second = snapshot_workspace(root, tmp_path / "two")
    assert first.git_head_sha != second.git_head_sha
    assert first.source_digest == second.source_digest


@pytest.mark.parametrize("raw", [b"\xff", b"{bad", b'{"a":1,"a":2}', b'{"x":NaN}'])
def test_skill_json_is_strict(skill_workspace, raw) -> None:
    (skill_workspace / ".looplab/skills/looplab-freehand/data.json").write_bytes(raw)
    with pytest.raises(ProtocolError):
        project_skill_files(skill_workspace)


def test_skill_bom_and_deep_directory(skill_workspace) -> None:
    root = skill_workspace / ".looplab/skills/looplab-freehand"
    (root / "SKILL.md").write_text("\ufeff---\nname: Project\nroles: [analyst]\n---\nText")
    assert guide.discover_skills(skill_workspace)["project/looplab-freehand"]["name"] == "Project"
    directory = root
    for _ in range(13):
        directory = directory / "child"
        directory.mkdir()
    with pytest.raises(ProtocolError):
        project_skill_files(skill_workspace)


def test_skill_parent_symlink_rejected(tmp_path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "outside"
    (outside / "skills" / "sample").mkdir(parents=True)
    (outside / "skills" / "sample" / "SKILL.md").write_text("outside")
    (root / ".looplab").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ProtocolError):
        project_skill_files(root)


def test_external_checkpoint_history_replay_and_visibility(tmp_path) -> None:
    from datetime import UTC, datetime
    from looplab.packs.upstream.checkpoints import CheckpointHistory

    snapshot = lineage_fixture()
    fence = d.ExecutionFence("store", 1)
    stage = d.StageRun("base", "fit", 1, "fit", "run", state=d.StageState.RUNNING, execution_fence=fence)
    snapshot = replace(snapshot, stages=(stage,), namespace_id="ns", store_incarnation_id="store")
    receipts = {}

    class Store:
        def transact(self, scope, callback) -> d.CommitReceipt:
            nonlocal snapshot
            view = SimpleNamespace(get_receipt=receipts.get, get_snapshot=lambda _: snapshot)
            plan = callback(view, d.AuthorityTime(datetime.now(UTC), "store"))
            if plan.receipt is not None:
                receipts[plan.receipt.key] = plan.receipt
            if plan.changes.stages:
                snapshot = replace(snapshot, stages=plan.changes.stages)
            return d.CommitReceipt(plan.receipt, d.Cursor(1), plan.replayed)

    artifact_store = Mock()
    history = CheckpointHistory(Store(), artifact_store)
    owner = d.AccessContext("owner", "ns", "session", "owner")
    path = tmp_path / "external"
    path.write_bytes(b"checkpoint")
    with pytest.raises(ProtocolError):
        history.register_external(owner, d.ActionKey("fake"), "run", fence, 1, path, durability="RESTORE_VERIFIED")
    first = history.register_external(owner, d.ActionKey("first"), "run", fence, 1, path)
    assert snapshot.stages[0].external_checkpoint["step"] == 1
    assert snapshot.stages[0].checkpoint_ref is None
    with pytest.raises(ProtocolError):
        history.register_external(owner, d.ActionKey("duplicate-step"), "run", fence, 1, path)
    graph = project_lineage(snapshot)
    digest = first.response["external_pin"]["sha256"]
    assert any(edge["to"] == "artifact:" + digest for edge in graph["edges"])
    failed = replace(snapshot.stages[0], state=d.StageState.FAILED)
    meter = build_meter(replace(snapshot, stages=(failed,)))
    assert meter["resumable_count"] == 1
    assert meter["resumable"][0]["checkpoint_ref"].startswith("external:")
    path.unlink()
    assert history.register_external(owner, d.ActionKey("first"), "run", fence, 1, path) == first
    artifact_store.put.assert_not_called()


def test_external_parent_symlink(tmp_path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "weights").write_bytes(b"data")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises((ValueError, OSError)):
        register_external(link / "weights")


def test_multi_parent_invalidation_and_validation() -> None:
    from looplab.core.state_machine import stale_cards

    snapshot = lineage_fixture()
    study = snapshot.studies[0]
    service = kernel_fixture()
    revision = d.ProtocolRevision("study", 1, "m", "a")
    card = d.Card(
        "c", "study", "h", state=d.CardState.PREPARED,
        depends_on=d.CardDependencies(parent_attempt_ids=("base", "second")),
    )
    assert stale_cards((card,), revision, ("second",))[0].state == d.CardState.STALE
    assert stale_cards((card,), revision, ("other",)) == ()
    for parents in (("base", "base"), ("foreign",), ("child",)):
        with pytest.raises(ProtocolError):
            service._parents(snapshot, study, parents, child="child")


def test_atomic_card_and_attempt_parents() -> None:
    from looplab.protocol import commands as cmd

    snapshot = lineage_fixture()
    study = snapshot.studies[0]
    card = d.Card(
        "c", "study", "h", state=d.CardState.PREPARED,
        depends_on=d.CardDependencies(parent_attempt_ids=("base", "second")),
    )
    snapshot = replace(snapshot, cards=(card,))
    contract = snapshot.experiments[0].eval_contract
    payload = cmd.ExperimentPayload(
        "new", "new", "new", "contract", "src", "cfg", (d.StageSpec("fit", "fit", ("true",)),),
        card_id="c", control_exp_id="base",
    )
    service = kernel_fixture()
    design, attempt, actual_card = service._new_experiment_design(
        cmd.SubmitExperiment("study", payload), snapshot, study, contract,
    )
    assert design.card_id == actual_card.card_id == "c"
    assert design.control_exp_id == "base"
    assert attempt.parent_attempt_ids == ("base", "second")
    assert attempt.parent_attempt_id is None
    bad = replace(payload, parent_attempt_ids=("base",))
    with pytest.raises(ProtocolError):
        service._new_experiment_design(cmd.SubmitExperiment("study", bad), snapshot, study, contract)


def test_cli_one_submission_contains_all_branch_metadata() -> None:
    snapshot = lineage_fixture()
    card = d.Card(
        "card", "study", "h", state=d.CardState.PREPARED,
        depends_on=d.CardDependencies(parent_attempt_ids=("base", "second")),
    )
    client = Mock()
    client.status.return_value = d.to_wire(replace(snapshot, cards=(card,)))
    client.invoke.return_value = Reply(200, {"response": {"attempt": {"attempt_id": "new"}}})
    options = SimpleNamespace(branch_parents=["base", "second"], branch_control="base", branch_hypothesis="h")
    arguments = {"study_id": "study", "kind": "experiment", "payload": {
        "attempt_id": "new", "experiment_id": "new",
    }}
    reply = cli._submit_with_branch(client, arguments, options)
    assert reply.status == 200
    assert client.invoke.call_count == 1
    payload = client.invoke.call_args.args[1]["payload"]
    assert payload["parent_attempt_ids"] == ["base", "second"]
    assert payload["control_exp_id"] == "base"
    assert payload["card_id"] == "card"


@pytest.mark.parametrize("state", [d.AttemptState.QUEUED, d.AttemptState.RUNNING, d.AttemptState.CRASHED])
def test_authority_verdict_refuses_unsettled_or_failed_attempt(state) -> None:
    from datetime import UTC, datetime

    snapshot = lineage_fixture()
    attempt = replace(snapshot.attempts[0], state=state)
    snapshot = replace(snapshot, attempts=(attempt,), study_fact_refs={"study": attempt.evidence_refs})
    payload = VerdictPayload(
        "base", d.ScientificAssessment.GO, d.ImplementationAssessment.CLEAN, "measured", attempt.evidence_refs,
    )
    with pytest.raises(ProtocolError):
        kernel_fixture()._verdict(
            payload, snapshot, snapshot.studies[0], d.AccessContext("owner", "ns", "session", "owner"),
            d.AuthorityTime(datetime.now(UTC), "store"), d.CommandKey("owner", "study", "v"),
        )


def test_authority_verdict_updates_attempt_and_lesson_atomically() -> None:
    from datetime import UTC, datetime

    snapshot = lineage_fixture()
    attempt = snapshot.attempts[0]
    snapshot = replace(snapshot, study_fact_refs={"study": attempt.evidence_refs})
    payload = VerdictPayload(
        "base", d.ScientificAssessment.GO, d.ImplementationAssessment.CLEAN, "measured", attempt.evidence_refs,
    )
    service = kernel_fixture()
    context = (
        snapshot, snapshot.studies[0], d.AccessContext("owner", "ns", "session", "owner"),
        d.AuthorityTime(datetime.now(UTC), "store"), d.CommandKey("owner", "study", "v"),
    )
    _, events, changes, outbox = service._verdict(payload, *context)
    assert changes.attempts[0].scientific_assessment == d.ScientificAssessment.GO
    assert changes.attempts[0].implementation_assessment == d.ImplementationAssessment.CLEAN
    assert {event.event_type for event in events} == {"attempt.assessed", "lesson.recorded"}
    assert outbox[0].kind == "project_knowledge"
    with pytest.raises(ProtocolError):
        service._verdict(replace(payload, evidence_refs=("foreign-evidence",)), *context)
    with pytest.raises(ValueError):
        replace(payload, evidence_refs=("base",))


def test_latest_control_and_min_direction() -> None:
    snapshot = lineage_fixture()
    experiments = tuple(
        replace(row, eval_contract=replace(row.eval_contract, direction="min"))
        for row in snapshot.experiments
    )
    failed = replace(snapshot.attempts[0], state=d.AttemptState.CRASHED, metrics={})
    success = replace(snapshot.attempts[0], attempt_id="successful-control", attempt_no=2, metrics={"quality": 0.5})
    snapshot = replace(snapshot, experiments=experiments, attempts=(failed, success, *snapshot.attempts[1:]))
    graph = project_lineage(snapshot)
    nodes = {row["id"]: row for row in graph["nodes"]}
    treatment = nodes["comparison"]
    assert treatment["control_attempt_id"] == "successful-control"
    assert treatment["metric_delta"] == pytest.approx(0.2)
    assert treatment["raw_metric_delta"] == pytest.approx(-0.2)
    assert "Δ None" not in svg_dag(graph)


def test_strategy_does_not_change_measurement_or_admission_digest() -> None:
    from looplab.protocol import commands as cmd

    service = kernel_fixture()
    study = d.Study("s", "ns", "domain", "task")
    owner = d.AccessContext("owner", "ns", "session", "owner")
    contracts = (
        d.EvalContract("fast", "c", "small", "score"),
        d.EvalContract("full", "c", "large", "score"),
    )
    spec = cmd.ProtocolSpec(eval_contracts=contracts)
    first = service._revision(study, spec, owner, "initial")
    for mode in ("anchor_spoke_stack", "freehand", "ablation_sweep", "custom"):
        strategy = {"mode": mode, "fast_contract_id": "fast", "full_contract_id": "full"}
        changed = service._revision(replace(study, protocol_rev=2), replace(
            spec, experiment_strategy=strategy,
        ), owner, "strategy")
        assert first.measurement_digest == changed.measurement_digest
        assert first.admission_digest == changed.admission_digest
        assert changed.experiment_strategy["mode"] == mode


def test_anchor_spokes_and_clean_win_threshold() -> None:
    snapshot = lineage_fixture()
    contract = snapshot.experiments[0].eval_contract
    strategy = {"mode": "anchor_spoke_stack", "fast_contract_id": "contract", "min_clean_wins_to_stack": 2}
    revision = d.ProtocolRevision("study", 1, "m", "a", eval_contracts=(contract,), experiment_strategy=strategy)
    attempts = tuple(
        replace(
            row, parent_attempt_ids=("base",), parent_attempt_id="base",
            implementation_assessment=d.ImplementationAssessment.CLEAN,
            scientific_assessment=d.ScientificAssessment.GO,
        ) if row.attempt_id in {"consumer", "other"} else row for row in snapshot.attempts
    )
    fact = "study-base:" + d.content_digest("study") + ":1:base"
    snapshot = replace(snapshot, attempts=attempts, revisions=(revision,), fact_refs=(fact,))
    graph = project_lineage(snapshot)
    summary = graph["strategy_summary"]
    assert summary["anchor_attempt_id"] == "base"
    assert summary["clean_wins"] == ["consumer", "other"]
    assert summary["ready_for_stack"]
    assert "⚓ ANCHOR" in svg_dag(graph)
    assert "READY TO STACK" in svg_dag(graph)
    assert next(row for row in graph["nodes"] if row["id"] == "base")["is_anchor"]


def test_promotion_preserves_pending_but_rejects_inconclusive() -> None:
    from looplab.packs.upstream.promotion import _promotion_revision

    snapshot = lineage_fixture()
    revision = d.ProtocolRevision("study", 1, "m", "a")
    attempt = replace(snapshot.attempts[0], implementation_assessment=d.ImplementationAssessment.CLEAN)
    snapshot = replace(snapshot, revisions=(revision,), attempts=(attempt,))
    selected = _promotion_revision(snapshot, "study", 1, "base", d.ArtifactRef("digest"), None)
    assert selected[1] == revision
    inconclusive = replace(attempt, scientific_assessment=d.ScientificAssessment.INCONCLUSIVE)
    with pytest.raises(ProtocolError):
        _promotion_revision(
            replace(snapshot, attempts=(inconclusive,)), "study", 1, "base", d.ArtifactRef("digest"), None,
        )


def test_explicit_full_contract_promotion_fence() -> None:
    from looplab.packs.upstream.promotion import _promotion_revision

    snapshot = lineage_fixture()
    fast = snapshot.experiments[0].eval_contract
    full = replace(fast, eval_contract_id="full", release_id="large")
    revision = d.ProtocolRevision(
        "study", 1, "m", "a", eval_contracts=(fast, full),
        experiment_strategy={"full_contract_id": "full", "require_full_contract_for_base": True},
    )
    attempt = replace(snapshot.attempts[0], implementation_assessment=d.ImplementationAssessment.CLEAN)
    snapshot = replace(snapshot, revisions=(revision,), attempts=(attempt,))
    with pytest.raises(ProtocolError):
        _promotion_revision(snapshot, "study", 1, "base", d.ArtifactRef("digest"), None)


def test_hypothesis_pagination_skips_closed_records() -> None:
    from fastapi import FastAPI
    from looplab.web.app import _mount_knowledge

    app = FastAPI()
    app.state.auth = lambda _: d.AccessContext("viewer", "ns", role="owner")
    pages = [
        d.GraphPage(entities=tuple({"state": "CLOSED"} for _ in range(100)), next_cursor=d.Cursor(100)),
        d.GraphPage(entities=({"state": "OPEN", "id": "visible"},)),
    ]
    knowledge = SimpleNamespace(query=Mock(side_effect=pages))
    service = SimpleNamespace(status=lambda *_: lineage_fixture(), knowledge=knowledge)
    _mount_knowledge(app, service)
    endpoint = next(route.endpoint for route in app.routes if route.path == "/api/knowledge")
    result = json.loads(endpoint(SimpleNamespace(app=app), kind="Hypothesis").body)
    assert result["items"] == [{"state": "OPEN", "id": "visible"}]
    assert result["next_cursor"] is None
    assert knowledge.query.call_count == 2


def test_cold_and_expired_telemetry_obtain_fresh_sample() -> None:
    clock = [1.0]
    sampler = Mock(return_value=[sample()])
    monitor = GPUTelemetry(ttl_s=10, clock=lambda: clock[0], sampler=sampler)
    assert monitor.snapshot()["status"] == "OK"
    clock[0] += 20
    assert monitor.snapshot()["status"] == "OK"
    assert sampler.call_count == 2


def test_telemetry_independent_devices_and_reservation_reset() -> None:
    clock = [10.0]
    monitor = GPUTelemetry(ttl_s=30, clock=lambda: clock[0])
    rows = [sample(), {**sample(), "id": "other"}]
    monitor.record(rows)
    clock[0] += 5
    monitor.record(rows)
    data = monitor.snapshot(refresh=False, occupied=["device"])
    by_id = {row["id"]: row for row in data["devices"]}
    assert not by_id["device"]["free"]
    assert by_id["other"]["free_idle_s"] == 5
    monitor.snapshot(refresh=False)
    clock[0] += 5
    monitor.record(rows)
    data = monitor.snapshot(refresh=False)
    by_id = {row["id"]: row for row in data["devices"]}
    assert by_id["device"]["free_idle_s"] == 0
    assert by_id["other"]["free_idle_s"] == 10


def test_unavailable_power_does_not_drop_device(monkeypatch) -> None:
    import looplab.adapters.compute.accelerators as accelerators

    device = SimpleNamespace(binding_id="GPU-a", resource_id="nvidia:GPU-a", externally_busy=False)
    monkeypatch.setattr(accelerators.NvidiaGPUProvider, "devices", lambda _: (device,))
    monkeypatch.setattr(accelerators, "_query", lambda *args, **kwargs: "GPU-a, 0, 0, 10, 100, [N/A]\n")
    rows = GPUTelemetry._read()
    assert len(rows) == 1 and rows[0]["power_w"] is None
    monitor = GPUTelemetry(sampler=lambda: rows)
    assert monitor.snapshot()["status"] == "OK"


def test_telemetry_failure_clears_availability() -> None:
    monitor = GPUTelemetry(sampler=Mock(side_effect=RuntimeError("driver error")))
    result = monitor.snapshot()
    assert result["status"] == "UNKNOWN"
    assert result["devices"] == []
    assert result["diagnostic"] == "RuntimeError"


def test_meter_and_cli_transport_body_parity() -> None:
    service = kernel_fixture()
    snapshot = lineage_fixture()
    service.authority.get_snapshot.return_value = snapshot
    service.authority.snapshot.return_value = snapshot
    actor = d.AccessContext("owner", "ns", "session", "owner")
    expected = service.dispatch("status", {"study_id": "study"}, actor)
    assert len(d.canonical_json(expected)) <= 2048
    client = Mock()
    client.invoke.return_value = Reply(200, d.to_wire(expected))
    code, raw = run_cli(["status", "study", "--json"], client)
    assert code == 0 and json.loads(raw) == d.to_wire(expected)
    assert "gpu_telemetry" not in json.loads(raw)
    client.http.request.assert_not_called()


def test_amend_strategy_preview_no_write_and_no_zero_driver(tmp_path) -> None:
    client = Mock()
    client.status.return_value = {
        "studies": [{"study_id": "s", "protocol_rev": 1, "driver_term": 0}],
        "revisions": [{"study_id": "s", "protocol_rev": 1, "eval_contracts": [], "budget": {}}],
    }
    client.invoke.return_value = Reply(200, {"response": {}})
    path = tmp_path / "protocol.json"
    path.write_text('{"experiment_strategy":{"mode":"freehand"}}')
    args = ["amend", "--study", "s", "--protocol-file", str(path), "--json"]
    code, raw = run_cli([*args, "--preview"], client)
    assert code == 0
    assert json.loads(raw)["diff"][0]["field"] == "experiment_strategy"
    client.invoke.assert_not_called()
    assert run_cli(args, client)[0] == 0
    assert "driver_term" not in client.invoke.call_args.args[1]
    link = tmp_path / "symlink.json"
    link.symlink_to(path)
    assert run_cli(["amend", "--study", "s", "--protocol-file", str(link), "--preview"], client)[0] != 0


def test_verify_state_rejects_unsafe_sidecar(tmp_path) -> None:
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE example (value TEXT)")
    (tmp_path / "state.db-wal").symlink_to(tmp_path / "outside")
    assert run_cli(["verify-state", "--state-dir", str(tmp_path), "--json"])[0] != 0


def test_dc_v1_property_fallback(monkeypatch) -> None:
    remote = ConfluenceDataCenterREST("https://example.invalid/wiki", "Bearer test")
    key = d.ActionKey("create")
    marker = publication_action_marker(key)
    page = Page("20", "LAB", "Results", "1", "text", "10")
    monkeypatch.setattr(remote, "find", lambda *_: None)
    monkeypatch.setattr(remote, "get", Mock(side_effect=[page, replace(page, action_marker=marker)]))
    request = Mock(side_effect=[{"id": "20"}, {"key": "looplab-publication", "value": marker}])
    monkeypatch.setattr(remote, "_request", request)
    result = remote.write(preview(), "text", None, key)
    assert result.action_marker == marker
    assert request.call_count == 2
    assert request.call_args.args == (
        "POST", "/content/20/property", {"key": "looplab-publication", "value": marker},
    )


def test_dc_property_readback(monkeypatch) -> None:
    remote = ConfluenceDataCenterREST("https://example.invalid", "Bearer test")
    request = Mock(side_effect=[
        {
            "id": "20", "space": {"key": "LAB"}, "title": "Results", "ancestors": [],
            "version": {"number": 1}, "body": {"storage": {"value": "content"}},
        },
        {"key": "looplab-publication", "value": "causal-marker"},
    ])
    monkeypatch.setattr(remote, "_request", request)
    assert remote.get("20").action_marker == "causal-marker"
    assert request.call_args.args[1] == "/content/20/property/looplab-publication"


def test_dc_existing_attachment_uses_update_endpoint(monkeypatch) -> None:
    remote = ConfluenceDataCenterREST("https://example.invalid/wiki", "Bearer test")
    row = {"id": "30", "_links": {"download": "/download/attachments/20/plot.svg?version=1"}}
    monkeypatch.setattr(remote, "_attachment", Mock(return_value=row))
    data = b"new contents"
    monkeypatch.setattr(remote, "_attachment_digest", Mock(side_effect=[None, sha256(data).hexdigest()]))
    upload = Mock()
    monkeypatch.setattr(remote, "_upload", upload)
    result = remote.upload_attachment("20", "plot.svg", data)
    assert result["verified"]
    upload.assert_called_once_with("/content/20/child/attachment/30/data", "plot.svg", data)


@pytest.mark.parametrize("url", [
    "https://other.invalid/download/attachments/20/plot.svg",
    "//other.invalid/download/attachments/20/plot.svg",
    "https://user@example.invalid/wiki/download/attachments/20/plot.svg",
    "/download/attachments/20/../plot.svg",
    "/download/attachments/21/plot.svg",
    "/download/attachments/20/%2e%2e",
])
def test_dc_rejects_untrusted_downloads(url) -> None:
    remote = ConfluenceDataCenterREST("https://example.invalid/wiki", "Bearer test")
    with pytest.raises(ValueError):
        remote._download_url({"_links": {"download": url}}, "20", "plot.svg")


def test_dc_download_preserves_context_and_query() -> None:
    remote = ConfluenceDataCenterREST("https://example.invalid/wiki", "Bearer test")
    link = {"_links": {"download": "/download/attachments/20/plot.svg?version=2"}}
    assert remote._download_url(link, "20", "plot.svg") == (
        "https://example.invalid/wiki/download/attachments/20/plot.svg?version=2"
    )

