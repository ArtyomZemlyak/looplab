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
from looplab.protocol.commands import decode_value, LessonPayload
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
    branch_verdict, lesson_payload, project_lineage, compute_blast_radius,
    annotate_graph, dag_layout, svg_dag, DEFECT_STAGES,
)
from looplab.adapters.compute.accelerators import GPUTelemetry
from looplab.core.meter import build_meter, gpu_accounting
from looplab.adapters.delivery.confluence_plugin import (
    ConfluenceDataCenterREST, Page, publication_action_marker,
)


def run_cli(args, client=None):
    output = StringIO()
    result = cli.main(args, client=client, stdout=output)
    return result, output.getvalue()


def git(root, *args):
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args],
        capture_output=True, text=True, timeout=10, check=True,
    ).stdout.strip()


def test_git_workspace_and_dirty_refusal(tmp_path):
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


def test_non_git_and_legacy_workspace(tmp_path):
    source = tmp_path / "workspace"
    source.mkdir()
    row = snapshot_workspace(source, tmp_path / "out")
    assert row.git_head_sha is row.git_branch is row.git_dirty is None
    assert decode_value(d.WorkspaceSnapshot, {"source_digest": "a"}).git_dirty is None


def test_git_timeout_is_unknown(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    import looplab.runtime.workspace as workspace

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(workspace, "_git", timeout)
    assert git_provenance(tmp_path)["git_dirty"] is None


@pytest.fixture
def skill_workspace(tmp_path):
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


def test_skill_snapshot_and_non_shadowing(skill_workspace, tmp_path):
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


def test_skill_cli_and_agent_hint(skill_workspace):
    code, raw = run_cli(["guide", "--workspace", str(skill_workspace), "--role", "analyst", "--json"])
    assert code == 0
    records = json.loads(raw)["skills"]
    assert len(records) == 2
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
def test_skill_symlinks_rejected(skill_workspace, tmp_path, component):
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
def test_skill_limits(skill_workspace, tmp_path, count, size):
    directory = skill_workspace / ".looplab/skills/looplab-freehand"
    for index in range(count):
        (directory / f"{index}.md").write_bytes(b"x" * size)
    with pytest.raises(ProtocolError):
        snapshot_tree(skill_workspace, tmp_path / "snapshot")


def gate(checks):
    return {"required_check_ids": ["one", "two"], "computed_checks": checks, "overall_pass": True}


@pytest.mark.parametrize("checks", [
    {"one": "PASS"},
    {"one": "PASS", "two": "UNKNOWN"},
    {"one": "PASS", "two": "FAIL"},
    {"one": "PASS", "two": "PASS", "extra": "PASS"},
    {"one": "PASS", "two": {"status": "NOT_MEASURED"}},
])
def test_gate_fail_closed(checks):
    receipt = gate(checks)
    assert evaluate_gate_receipt(receipt)["overall_pass"] is False
    envelope = d.TaskEnvelope("o", "i", 1, "looplab.gate_receipt/v1", {
        "required_check_ids": ["one", "two"],
    })
    obligation = d.Obligation("o", "n", "s", "gate", envelope)
    result = SchemaReadbackVerifier(None, d.AccessContext("a", "n"))(obligation, receipt)
    assert not result.accepted
    assert result.payload["overall_pass"] is False


def test_gate_ignores_claimed_summary_and_requires_frozen_set():
    row = gate({"one": {"status": "PASS"}, "two": "PASS"})
    row["overall_pass"] = False
    assert evaluate_gate_receipt(row)["overall_pass"]
    assert not evaluate_gate_receipt(row, ["one", "two", "three"])["overall_pass"]
    for required in ([], ["one", "one"], [""]):
        with pytest.raises(ValueError):
            evaluate_gate_receipt({**row, "required_check_ids": required})


def test_holm_and_two_sided_probabilities():
    adjusted, flags = holm_bonferroni([0.04, 0.01, 0.03])
    assert adjusted == pytest.approx((0.06, 0.03, 0.06))
    assert flags == (False, True, False)
    assert holm_bonferroni([0, 0.025])[1] == (True, True)
    assert p_value(0) == 1
    assert p_value(1.96) == pytest.approx(0.0499958, abs=1e-6)
    assert p_value(-1.96) == p_value(1.96)
    assert paired_p_value([1, 2, 3], [1, 2, 3]) == 1


@pytest.mark.parametrize("values", [[], [float("nan")], [float("inf")], [-1], [1.01], [True]])
def test_holm_invalid(values):
    with pytest.raises(ValueError):
        holm_bonferroni(values)


def vault_fixture(tmp_path, *, vector=False, ledger=False, precheck=None):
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


def ticket_state(vault):
    with sqlite3.connect(vault.path) as db:
        return db.execute("SELECT state FROM protected_tickets WHERE ticket='ticket'").fetchone()[0]


def vector_result(*, p=0.001, guard="PASS", sequence=None):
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
def test_vault_preburn_validation_is_recoverable(tmp_path, mode):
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


def test_vault_rejects_arm_reordering_before_burn(tmp_path):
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
def test_vector_score_scientific_loss_is_terminal(tmp_path, guard, p, expected, with_ledger):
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
def test_post_disclosure_failure_never_unburns(tmp_path, problem):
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
    assert ticket_state(vault) == "PRE_READ_BURNED"
    assert vault.alpha_ledger.lockbox_view().slots[0].state == "OUTCOME_UNKNOWN"
    with pytest.raises(ProtocolError):
        vault.score(actor, admission, predictions, reader)


def test_legacy_scalar_vault_bytes_preserved(tmp_path):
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


def test_external_pin_streaming_no_cas_copy(tmp_path):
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


def test_external_pin_identity_durability_and_symlink(tmp_path):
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


def lineage_fixture():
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
                         metrics={"quality": 0.1 if key == "base" else 0.3}, **kwargs)

    attempts = (
        attempt("base", artifact_refs=(d.ArtifactRef("e" * 64),), device_hours_spent=2.5),
        attempt("second"), attempt("combined", parent_attempt_ids=("base", "second")),
        attempt("comparison"), attempt("consumer"), attempt("other"), attempt("legacy"),
    )
    stage = d.StageRun("consumer", "eval", 1, "eval", "i",
                       spec=d.StageSpec("eval", "eval", inputs={"model": {"sha256": "e" * 64}}))
    return d.AuthoritySnapshot(studies=(study,), experiments=experiments, attempts=attempts, stages=(stage,))


@pytest.mark.parametrize("decision", ["GO", "STACK", "PIVOT", "KILL"])
def test_branch_decisions(decision):
    assert branch_verdict("a", decision, "reason").decision == decision


@pytest.mark.parametrize("impl", ["DEFECTIVE_IMPL", "INERT_PATH", "LEAKAGE_DETECTED"])
def test_defective_implementation_cannot_kill_hypothesis(impl):
    verdict = branch_verdict("a", "KILL", "failure", impl=impl, scope="hypothesis")
    assert verdict.decision == "PIVOT"
    assert verdict.verdict_scope == "implementation"
    assert verdict.reason
    payload = lesson_payload("a", d.to_wire(verdict), ["e"])
    assert payload["direction_assessment"] == "UNTESTED_DUE_TO_IMPL"
    forged = dict(payload)
    forged["applicability_scope"] = {
        "looplab_branch": {"decision": "KILL", "verdict_scope": "hypothesis", "impl_status": impl},
    }
    with pytest.raises(ValueError):
        decode_value(LessonPayload, forged)


def test_clean_hypothesis_kill_and_multi_parent():
    verdict = branch_verdict("combined", "KILL", "failed", scope="hypothesis")
    assert verdict.decision == "KILL"
    lesson = lesson_payload("combined", d.to_wire(verdict), ["e"])
    assert lesson["direction_assessment"] == "REFUTED"
    snapshot = lineage_fixture()
    graph = project_lineage(snapshot, [lesson])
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
def test_blast_radius_all_stages(stage):
    snapshot = lineage_fixture()
    original = d.content_digest(snapshot)
    graph = project_lineage(snapshot)
    result = compute_blast_radius("base", stage, graph)
    assert result["base"]["classification"] == "CONFIRMED_AFFECTED"
    assert result["other"]["classification"] == "UNAFFECTED"
    assert result["legacy"]["classification"] == "UNKNOWN_LEGACY"
    if stage == "train_data":
        assert result["base"]["action"] == "RETRAIN_REQUIRED"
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


def test_blast_radius_cycle_and_svg_xss():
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


def test_cli_branch_flags_and_verdict():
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
    assert code == 0 and json.loads(raw)["verdict"]["decision"] == "PIVOT"
    submitted = client.invoke.call_args.args[1]
    assert submitted["kind"] == "lesson"
    assert submitted["payload"]["direction_assessment"] == "UNTESTED_DUE_TO_IMPL"


def test_knowledge_route_and_svg_dashboard():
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


def sample(free=True, sm=0):
    return {"id": "device", "sm_util_pct": sm, "mem_util_pct": 5,
            "vram_used_mib": 100, "vram_total_mib": 1000, "power_w": 20, "free": free}


def test_telemetry_ttl_and_idle_continuity():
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


def test_telemetry_nonblocking_and_no_gpu(monkeypatch):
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


def test_gpu_accounting_preserves_pending_spend():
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


def test_cli_status_telemetry():
    client = Mock()
    client.invoke.return_value = Reply(200, {"resources": {"useful_gpu_hours": 5, "failed_gpu_hours": 1}})
    client.http.request.return_value = Reply(200, {"status": "OK", "devices": [sample()]})
    for options in (["status"], ["status", "--json"]):
        code, raw = run_cli(options, client)
        data = json.loads(raw)
        assert code == 0
        assert data["gpu_telemetry"]["status"] == "OK"
        assert data["resources"]["failed_gpu_hours"] == 1


def test_verify_state_nested_corruption_and_empty(tmp_path):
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


def test_amend_preview_no_mutation_and_apply(tmp_path):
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


def preview(page_id=None):
    return SimpleNamespace(space="LAB", title="Results", expected_parent_id="10", page_id=page_id)


def test_dc_create_readback_after_lost_response(monkeypatch):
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


def test_dc_update_increment_and_conflict(monkeypatch):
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


def test_dc_ambiguous_write_without_proof_does_not_retry(monkeypatch):
    remote = ConfluenceDataCenterREST("https://example.invalid", "Bearer test")
    find = Mock(return_value=None)
    request = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(remote, "find", find)
    monkeypatch.setattr(remote, "_request", request)
    with pytest.raises(OSError):
        remote.write(preview(), "content", None, d.ActionKey("lost"))
    assert find.call_count == 2
    assert request.call_count == 1


def test_dc_attachment_download_readback_and_no_duplicate(monkeypatch):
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


def test_dc_real_v1_read_shape(monkeypatch):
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
