"""Contract coverage for the SQLite knowledge graph and both KB connectors."""

import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import cast

import pytest

from looplab import build_local_runtime
from looplab.adapters.knowledge import (
    ConfluenceKnowledgeSync,
    ConfluencePage,
    MarkdownWikiKnowledgeSync,
    SQLiteKnowledgeStore,
)
from looplab.protocol import commands as cmd
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError

ALICE = d.AccessContext("alice", "research")
BOB = d.AccessContext("bob", "research")
OWNER = d.AccessContext("owner", "research", role="owner")
_ProjectionRecord = d.JSONMap | tuple[str, d.JSONMap, str | None]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SQLiteKnowledgeStore]:
    with SQLiteKnowledgeStore(tmp_path / "knowledge.sqlite") as db:
        yield db


def ingest(
    store: SQLiteKnowledgeStore, *records: _ProjectionRecord, namespace: str = "research",
) -> d.ProjectionReceipt:
    expected = store.watermark(namespace)
    events = []
    for seq, record in enumerate(records, expected.last_authority_seq + 1):
        if isinstance(record, tuple):
            event_type, payload, study_id = record
        else:
            event_type, payload, study_id = "project", record, None
        events.append(d.AuthorityEvent(f"event-{seq}", namespace, event_type, "authority", payload, study_id, seq=seq))
    watermark = d.ProjectionWatermark(namespace, expected.last_authority_seq + len(records))
    return store.apply(d.ProjectionBatch(namespace, tuple(events), watermark), expected)


def grant(principal: str = "*", *, policy: str = "default", permission: str = "read") -> dict[str, dict[str, str]]:
    return {"acl_grant": {"acl_policy_id": policy, "principal_pattern": principal, "permission": permission}}


def allow_sync(store: SQLiteKnowledgeStore) -> None:
    ingest(store, *(grant("alice", permission=permission) for permission in ("read", "write", "sync")))


def entity(
    kind: str, entity_id: str, *, title: str | None = None, body: str = "",
    payload: d.JSONMap | None = None, **extra: object,
) -> d.JSONMap:
    return {"entity": {"type_id": kind, "entity_id": entity_id, "canonical_title": title or entity_id,
                       "summary_text": body, "payload": payload or {}, **extra}}


def problem(state: str, *, evidence: str | None = None, criteria_met: bool = False) -> d.JSONMap:
    return {
        **entity("Problem", "leakage", title="Leakage", payload={
            "state": state, "resolution_criteria": "Protected replay finds no overlap", "question_ids": ["review"],
        }),
        "evidence_ref": evidence, "criteria_met": criteria_met,
    }


def page_ids(page: d.GraphPage | d.RetrievalPage) -> list[str]:
    return [cast(str, row["entity_id"]) for row in page.items]


def test_cross_domain_concept_join_returns_experiments_lessons_and_scopes(store: SQLiteKnowledgeStore) -> None:
    ingest(store, grant(), entity("Concept", "hard-negative"),
           entity("Experiment", "ranking", concept_ids=["hard-negative"], domain_ids=["recsys"],
                  study_ids=["ranking-study"], payload={"endpoint": "ndcg", "fidelity": "full", "control": "baseline"}),
           entity("Lesson", "search-lesson", concept_ids=["hard-negative"], domain_ids=["search"],
                  payload={"direction_assessment": "SUPPORTED", "implementation_status": "VALID_IMPL",
                           "applicability_scope": {"data_regime": "sparse", "scale": "small"}}),
           entity("Experiment", "retrieval", concept_ids=["hard-negative"], domain_ids=["embeddings"],
                  payload={"endpoint": "recall", "inferential_tier": "EXPLORATORY"}))
    query = d.GraphQuery("research", "hard-negative", type_ids=("Experiment", "Lesson"))
    statements = []
    store._db.set_trace_callback(statements.append)
    try:
        page = store.query(query, ALICE)
    finally:
        store._db.set_trace_callback(None)
    assert len([stmt for stmt in statements if stmt.lstrip().startswith(("SELECT", "WITH"))]) == 1
    assert page_ids(page) == ["ranking", "retrieval", "search-lesson"]
    assert page.items == page.entities
    assert {row["domain_ids"][0] for row in page.items} == {"recsys", "search", "embeddings"}
    assert page.items[0]["comparison_scopes"][0]["endpoint"] == "ndcg"
    assert page.items[1]["comparison_scopes"][0]["endpoint"] == "recall"
    assert page.items[2]["comparison_scopes"][0]["data_regime"] == "sparse"
    assert len(page.edges) == 3
    assert page_ids(store.query(replace(query, domain_ids=("search",)), ALICE)) == ["search-lesson"]
    first = store.query(replace(query, limit=1), ALICE)
    assert page_ids(first) == ["ranking"]
    assert page_ids(store.query(replace(query, cursor=first.next_cursor), ALICE)) == ["retrieval", "search-lesson"]


def test_named_authority_events_project_study_problem_occurrences_and_lesson(store: SQLiteKnowledgeStore) -> None:
    study = d.Study("ranking-v1", "research", "recsys", "ranking")
    incident = d.Problem("research", "overlap", "Protected replay finds no overlap", question_ids=("review",))
    occurrence = d.ProblemOccurrence("hit", "research", "overlap", study.study_id, study.domain_id)
    ingest(
        store, grant(),
        ("study.started", {"study": study}, study.study_id),
        ("study.started", {"domain": {"domain_id": "search", "name": "Search"}, "driver_term": 1}, "search-v1"),
        ("study.started", {"driver_term": 1}, "historical-study"),
        ("problem.recorded", {"problem": incident, "problem_occurrence": occurrence}, study.study_id),
        ("question.recorded", {"question_id": "review", "title": "Does the split overlap?"}, study.study_id),
        ("problem.transitioned", {
            # The journal round-trips nested DTOs as JSON objects.
            "problem": d.to_wire(replace(incident, state=d.ProblemState.PROVEN, evidence_refs=("audit",))),
            "problem_occurrence": {"occurrence_id": "hit", "state": "PROVEN", "evidence_ref": "audit"},
        }, study.study_id),
        ("lesson.recorded", {
            "lesson_id": "overlap-lesson", "summary_text": "Аудит split leakage",
            "direction_assessment": "UNTESTED_DUE_TO_IMPL", "implementation_status": "REFUTED_DESIGN_INSTANCE",
            "evidence_refs": ["audit"], "applicability_scope": {"domain_id": "recsys", "scope_key": "ranking"},
        }, study.study_id),
    )
    studies = store.query(d.GraphQuery("research", type_ids=("Study",)), ALICE)
    assert {row["entity_id"]: row["domain_ids"] for row in studies.items} == {
        "historical-study": (), "ranking-v1": ("recsys",), "search-v1": ("search",),
    }
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT domain_id, name FROM domains ORDER BY domain_id").fetchall() == [
            ("recsys", "recsys"), ("search", "Search"),
        ]
    assert page_ids(store.proven_problems(d.GraphQuery("research"), ALICE)) == ["overlap"]
    graph = store.query(d.GraphQuery("research", "overlap"), ALICE)
    pattern, question = graph.items
    assert pattern["payload"]["evidence_refs"] == ("audit",)
    assert pattern["occurrences"][0]["state"] == "PROVEN"
    assert pattern["occurrences"][0]["domain_id"] == "recsys"
    assert question["type_id"] == "Question"
    assert {(e["edge_type_id"], e["source_id"], e["target_id"]) for e in graph.edges} == {
        ("raises", "overlap", "review"), ("investigates", "review", "overlap"),
    }
    lesson, = store.search(d.RetrievalQuery("research", "аудит leakage"), ALICE).items
    row, = store.query(d.GraphQuery("research", lesson["entity_id"]), ALICE).items
    assert row["domain_ids"] == ("recsys",)
    assert row["payload"]["direction_assessment"] == "UNTESTED_DUE_TO_IMPL"
    assert row["payload"]["implementation_status"] == "REFUTED_DESIGN_INSTANCE"

    start = store.watermark("research")
    with pytest.raises(ProtocolError, match="recorded as SUSPECTED"):
        ingest(store, ("problem.recorded", {
            "problem_id": "unsubstantiated", "state": "PROVEN", "resolution_criteria": "Run the check",
        }, study.study_id))
    with pytest.raises(ProtocolError, match="requires evidence"):
        ingest(store, ("problem.transitioned", {"problem_id": "overlap", "state": "PARTIALLY_MITIGATED"},
                       study.study_id))
    with pytest.raises(ProtocolError, match="evidence_ref"):
        ingest(store, ("problem.transitioned", {
            "problem_id": "overlap", "state": "PARTIALLY_MITIGATED", "evidence_ref": "pattern-repair",
            "problem_occurrence": {"occurrence_id": "hit", "state": "PARTIALLY_MITIGATED"},
        }, study.study_id))
    assert store.watermark("research") == start
    persisted = store.query(d.GraphQuery("research", "overlap"), ALICE).items[0]
    assert persisted["payload"]["state"] == persisted["occurrences"][0]["state"] == "PROVEN"


def test_local_runtime_projects_accepted_study_problem_and_lesson(tmp_path: Path) -> None:
    runtime = build_local_runtime(tmp_path / "runtime", namespace_id="research", volatile_demo=True)
    try:
        runtime.service.start(cmd.StartCommand(create_spec=cmd.CreateStudySpec("run", "task"), domain="search"), OWNER)
        runtime.service.submit(cmd.SubmitProblem("run", cmd.ProblemPayload(
            "regression", resolution_criteria="Protected replay passes", question_ids=("review",),
        )), OWNER)
        runtime.service.submit(cmd.SubmitProblem("run", cmd.ProblemPayload(
            "regression", state=d.ProblemState.PROVEN, evidence_ref="split-audit",
        )), OWNER)
        runtime.service.submit(cmd.SubmitLesson("run", cmd.LessonPayload(
            "failed-implementation", d.DirectionAssessment.UNTESTED_DUE_TO_IMPL,
            d.ImplementationStatus.REFUTED_DESIGN_INSTANCE, {"scope_key": "ranking"}, ("split-audit",),
        )), OWNER)
        assert runtime.authority.snapshot(d.AuthorityQuery("research", "run"), OWNER).guards == ()

        assert runtime.sync_knowledge(OWNER).applied >= 4
        assert runtime.sync_knowledge(OWNER).applied == 0
        ingest(runtime.knowledge, grant())
        rows = {row["entity_id"]: row for row in runtime.knowledge.query(d.GraphQuery("research"), ALICE).items}
        assert rows["run"]["domain_ids"] == ("search",)
        assert rows["regression"]["payload"]["state"] == "PROVEN"
        assert rows["regression"]["occurrences"][0]["study_id"] == "run"
        assert rows["failed-implementation"]["payload"]["implementation_status"] == "REFUTED_DESIGN_INSTANCE"
    finally:
        runtime.close()


def _concept_domain_records(concept: str, domains: tuple[str, ...]) -> Iterator[_ProjectionRecord]:
    """Build linked experiments, lessons, and recorded occurrences across domains."""
    for domain in domains:
        study_id = f"{domain}-study"
        yield "study.started", {"domain_id": domain}, study_id
        for seq in range(256):
            yield "experiment_registered", {
                "experiment": {"experiment_id": f"{domain}-{seq:03}", "scope_key": "batch"},
                "concept_ids": [concept],
            }, study_id
        yield "lesson.recorded", {
            "lesson_id": f"{domain}-lesson", "concept_ids": [concept],
            "summary_text": "Калибровка контроль calibration",
            "applicability_scope": {"domain_id": domain},
        }, study_id
        problem_id = f"{domain}-regression"
        yield "problem.recorded", {
            "problem_id": problem_id, "resolution_criteria": "Confirm repair with a protected replay",
            **({"concept_ids": [concept]} if domain == "tabular" else {}),
        }, study_id
        yield "problem.transitioned", {
            "problem_id": problem_id, "state": "PROVEN", "evidence_ref": f"{domain}-audit",
        }, study_id
        yield {"problem_occurrence": d.ProblemOccurrence(
            f"{domain}-hit", "research", problem_id, study_id, domain,
            experiment_id=f"{domain}-000", evidence_ref=f"{domain}-audit", state=d.ProblemState.PROVEN,
        )}


def test_cross_domain_concept_at_scale_with_pre_retrieval_acl(
    store: SQLiteKnowledgeStore, record_property: Callable[[str, object], None],
) -> None:
    domains = ("recsys", "embeddings", "search", "tabular")
    concept = "concept-01"
    slug = "hard-negative-mining"
    experiment_ids = {f"{domain}-{seq:03}" for domain in domains for seq in range(256)}
    lesson_ids = {f"{domain}-lesson" for domain in domains}
    problem_ids = {f"{domain}-regression" for domain in domains}
    ingest(store, grant(), entity("Concept", concept, payload={"slug": slug}),
           *_concept_domain_records(concept, domains), entity("Experiment", "public-arm-on-hidden-concept"),
           ("problem.recorded", {
               "problem_id": "hidden-path-regression", "resolution_criteria": "Run the check",
           }, "search-study"),
           ("problem.transitioned", {
               "problem_id": "hidden-path-regression", "state": "PROVEN", "evidence_ref": "audit",
           }, "search-study"),
           ("problem.recorded", {
               "problem_id": "suspected-regression", "resolution_criteria": "Run the check",
               "concept_ids": [concept],
           }, "search-study"))
    fts = d.RetrievalQuery("research", "калибровка calibration", limit=4)
    before = store.search(fts, ALICE)
    assert page_ids(before) == sorted(lesson_ids)
    assert before.next_cursor is None and all("[Калибровка]" in row["snippet"] for row in before.items)

    ingest(store, grant("bob", policy="restricted"),
           entity("Experiment", "hidden-arm", concept_ids=[concept], acl_policy_id="restricted"),
           entity("Lesson", "hidden-lesson", body="Калибровка calibration secretlabel",
                  concept_ids=[concept], acl_policy_id="restricted"),
           {"problem_occurrence": d.ProblemOccurrence(
               "hidden-hit", "research", "hidden-path-regression", "search-study", "search",
               experiment_id="hidden-arm", evidence_ref="audit", state=d.ProblemState.PROVEN,
           )},
           entity("Concept", "hidden-concept", payload={"slug": "secret-topic"}, acl_policy_id="restricted"),
           entity("Experiment", "public-arm-on-hidden-concept", concept_ids=["hidden-concept"]))
    ingest(store, grant(), entity("Concept", concept, payload={"slug": slug}),
           entity("Lesson", "foreign-lesson", body="Калибровка calibration secretlabel", concept_ids=[concept]),
           namespace="another")
    statements = []
    store._db.set_trace_callback(statements.append)
    try:
        start = perf_counter()
        page = store.query_cross_domain_concept(slug, ALICE)
        elapsed_ms = (perf_counter() - start) * 1000
    finally:
        store._db.set_trace_callback(None)
    record_property("cross_domain_query_ms", round(elapsed_ms, 2))
    assert elapsed_ms < 150
    assert sum(stmt.lstrip().startswith(("SELECT", "WITH")) for stmt in statements) == 1
    assert len(page.items) == len(experiment_ids | lesson_ids | problem_ids) == 1032
    assert page_ids(page) == sorted(experiment_ids | lesson_ids | problem_ids)
    experiment_domains = Counter(row["domain_ids"][0] for row in page.items if row["type_id"] == "Experiment")
    assert experiment_domains == dict.fromkeys(domains, 256)
    assert {row["domain_ids"] for row in page.items if row["type_id"] == "Problem"} == {
        (domain,) for domain in domains
    }
    assert page.next_cursor is None
    filtered = store.query_cross_domain_concept(concept, ALICE, domain_ids=("tabular",), limit=257)
    assert filtered.next_cursor is not None
    remaining = store.query_cross_domain_concept(concept, ALICE, domain_ids=("tabular",), limit=257,
                                                 cursor=filtered.next_cursor)
    assert len(remaining.items) == 1 and remaining.next_cursor is None

    assert store.query_cross_domain_concept("secret-topic", ALICE) == d.GraphPage()
    assert len(store.query_cross_domain_concept("secret-topic", BOB).items) == 1
    assert {"hidden-arm", "hidden-lesson", "hidden-path-regression"} <= set(
        page_ids(store.query_cross_domain_concept(slug, BOB))
    )
    hidden_path, = store.proven_problems(d.GraphQuery("research", "hidden-path-regression"), ALICE).items
    assert hidden_path["occurrences"] == hidden_path["domain_ids"] == ()
    assert store.search(fts, ALICE) == before  # Same rows, page count, snippets, and scores.
    assert store.search(replace(fts, text="secretlabel"), ALICE) == d.RetrievalPage()
    assert page_ids(store.search(replace(fts, text="secretlabel"), BOB)) == ["hidden-lesson"]
    with pytest.raises(ProtocolError) as error:
        store.search(replace(fts, namespace_id="another"), ALICE)
    assert error.value.code == ErrorCode.FORBIDDEN_CAPABILITY


def test_problem_lifecycle_occurrences_and_bidirectional_questions(store: SQLiteKnowledgeStore) -> None:
    ingest(store, grant(), problem("SUSPECTED"),
           {"question": d.Question("research", "review", "Does the split overlap?")})
    query = d.GraphQuery("research", "leakage")
    assert store.proven_problems(query, ALICE).items == ()
    start = store.watermark("research")
    for value in (problem("PROVEN"), problem("PROVEN", evidence=" "), problem("RESOLVED", evidence="audit")):
        with pytest.raises(ProtocolError) as error:
            ingest(store, value)
        assert error.value.code == ErrorCode.INVALID_REQUEST
        assert store.watermark("research") == start

    ingest(store, problem("PROVEN", evidence="overlap-audit"), {
        "problem_occurrence": d.ProblemOccurrence("hit", "research", "leakage", "s1", "search",
                                                 "e1", "a1", "data-v1", "overlap-audit", d.ProblemState.PROVEN),
    })
    proven = store.proven_problems(replace(query, domain_ids=("search",)), ALICE)
    assert page_ids(proven) == ["leakage"]
    assert proven.items[0]["payload"]["evidence_refs"] == ("overlap-audit",)
    assert proven.items[0]["occurrences"][0]["dataset_release"] == "data-v1"
    assert {(e["edge_type_id"], e["source_id"], e["target_id"]) for e in proven.edges} == {
        ("raises", "leakage", "review"), ("investigates", "review", "leakage"),
    }
    ingest(store, problem("PARTIALLY_MITIGATED", evidence="rewrite-audit"))
    with pytest.raises(ProtocolError, match="criteria"):
        ingest(store, problem("RESOLVED", evidence="protected-replay"))
    ingest(store, problem("RESOLVED", evidence="protected-replay", criteria_met=True))
    assert page_ids(store.proven_problems(query, ALICE)) == []
    graph = store.query(query, ALICE)
    assert graph.items[0]["payload"]["state"] == "RESOLVED"
    assert graph.items[0]["occurrences"][0]["state"] == "PROVEN"
    ingest(store, problem("REOPENED", evidence="regression"), problem("PROVEN", evidence="reproduced"))
    assert page_ids(store.proven_problems(query, ALICE)) == ["leakage"]


def test_dynamic_type_and_edge_registry_and_dependency_cycle(store: SQLiteKnowledgeStore) -> None:
    store.register_entity_type("MetricNote", "example/metric-note", 1)
    store.register_entity_type("MetricNote", "example/metric-note", 2)
    store.register_edge_type("traces_metric", "example/metric-trace", (("MetricNote", "MetricNote"),),
                             cycle_policy="dag_strict")
    ingest(store, grant(), entity("MetricNote", "one"), entity("MetricNote", "two"))
    edge = {"edge_id": "one-two", "edge_type_id": "traces_metric", "source_id": "one", "target_id": "two"}
    ingest(store, {"edge": edge})
    assert page_ids(store.query(d.GraphQuery("research", "two"), ALICE)) == ["one", "two"]
    with pytest.raises(ProtocolError, match="cycle"):
        ingest(store, {"edge": {**edge, "edge_id": "reverse", "source_id": "two", "target_id": "one"}})
    with pytest.raises(ProtocolError, match="unknown"):
        ingest(store, entity("Unregistered", "three"))
    with sqlite3.connect(store.path) as db:
        tables = db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
        assert len(tables) == 24
        assert any(name == "extension_projection" for name, _ in tables)
        assert all("CHECK" not in sql.upper() for _, sql in tables if sql)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_two_axis_lessons_keep_validated_direction_separate(store: SQLiteKnowledgeStore) -> None:
    ingest(store, grant(), entity("Lesson", "direction", payload={
        "direction_assessment": "SUPPORTED", "implementation_status": "VALID_IMPL", "evidence_refs": ["first"],
        "applicability_scope": {"domain": "search"},
    }))
    with pytest.raises(ProtocolError, match="cannot establish"):
        ingest(store, entity("Lesson", "direction", payload={
            "direction_assessment": "REFUTED", "implementation_status": "REFUTED_DESIGN_INSTANCE",
        }))
    ingest(store, entity("Lesson", "direction", payload={
        "direction_assessment": "UNTESTED_DUE_TO_IMPL", "implementation_status": "REFUTED_DESIGN_INSTANCE",
        "evidence_refs": ["second"], "applicability_scope": {"domain": "recsys"},
    }))
    lesson = store.query(d.GraphQuery("research", "direction"), ALICE).items[0]["payload"]
    assert lesson["direction_assessment"] == "SUPPORTED"
    assert lesson["implementation_status"] == "REFUTED_DESIGN_INSTANCE"
    assert lesson["evidence_refs"] == ("first", "second")
    assert lesson["applicability_scope"] == {"domain": "search"}


def test_unicode_search_and_pre_retrieval_acl_no_score_count_or_neighbor_leak(store: SQLiteKnowledgeStore) -> None:
    ingest(store, grant(), grant("bob", policy="restricted"),
           entity("Concept", "calibration", title="Calibration", body="softmax_temperature tuning"),
           {"alias": {"concept_id": "calibration", "alias_text": "Калибровка", "language": "ru"}})
    query = d.RetrievalQuery("research", "калибровка softmax_temperature", limit=1)
    before = store.search(query, ALICE)
    assert page_ids(before) == ["calibration"]
    assert before.next_cursor is None and "[softmax_temperature]" in before.items[0]["snippet"]
    ingest(store, entity("Concept", "hidden-concept", title="Секретная калибровка", acl_policy_id="restricted"),
           {"alias": {"concept_id": "hidden-concept", "alias_text": "Private_alias"}},
           entity("Experiment", "hidden-experiment", title="Калибровка softmax_temperature secret",
                  acl_policy_id="restricted", concept_ids=["calibration"], domain_ids=["recsys"]))
    ingest(store, grant(), entity("Concept", "calibration", title="Калибровка softmax_temperature чужая"),
           namespace="another")
    assert store.search(query, ALICE) == before
    assert store.search(d.RetrievalQuery("research", "Private_alias"), ALICE).items == ()
    assert page_ids(store.search(d.RetrievalQuery("research", "Private_alias"), BOB)) == ["hidden-concept"]
    assert store.query(d.GraphQuery("research", "calibration"), ALICE).edges == ()
    assert page_ids(store.query(d.GraphQuery("research", "hidden-experiment"), ALICE)) == []
    with pytest.raises(ProtocolError) as error:
        store.search(d.RetrievalQuery("another", "Калибровка"), ALICE)
    assert error.value.code == ErrorCode.FORBIDDEN_CAPABILITY
    revoke = grant("bob", policy="restricted")["acl_grant"]
    ingest(store, {"acl_revoke": revoke})
    assert store.search(d.RetrievalQuery("research", "Private_alias"), BOB).items == ()


def test_watermark_rejects_regression_stale_writer_and_rolls_back_whole_batch(store: SQLiteKnowledgeStore) -> None:
    expected = d.ProjectionWatermark("research", 0)
    assert ingest(store, grant(), entity("Concept", "first")).applied == 2
    current = store.watermark("research")
    with pytest.raises(ProtocolError, match="backwards"):
        store.apply(d.ProjectionBatch("research", (), expected), current)
    with pytest.raises(ProtocolError, match="stale"):
        store.apply(d.ProjectionBatch("research", (), current), expected)
    with pytest.raises(ProtocolError):
        ingest(store, entity("Concept", "rolled-back"), entity("MissingType", "invalid"))
    assert store.watermark("research") == current
    assert page_ids(store.query(d.GraphQuery("research"), ALICE)) == ["first"]
    with SQLiteKnowledgeStore(store.path) as reopened:
        assert reopened.watermark("research") == current


def _wiki_target(name: str) -> d.PublicationTarget:
    return d.PublicationTarget("obsidian", name, "research")


def test_markdown_roundtrip_wikilink_conflict_and_durable_resolution(
    store: SQLiteKnowledgeStore, tmp_path: Path,
) -> None:
    allow_sync(store)
    ingest(store, entity("Concept", "calibration", body="Use [[anchors/temperature|temperature]]."),
           entity("Concept", "softmax", title="Temperature", body="Tune the softmax."),
           {"alias": {"concept_id": "calibration", "alias_text": "Калибровка", "language": "ru"}})
    root = tmp_path / "vault"
    target, linked = _wiki_target("calibration.md"), _wiki_target("anchors/temperature.md")
    with MarkdownWikiKnowledgeSync(root, store, ALICE) as sync:
        batch = d.EditorialBatch(tuple(sync.export_intent(id_, target_) for id_, target_ in (
            ("calibration", target), ("softmax", linked),
        )))
        assert [row.status for row in sync.preview(batch)] == ["create", "create"]
        assert not root.exists()
        exported = sync.push(batch, d.ActionKey("export"))
        assert exported.conflicts == ()
        assert sync.readback(target) == exported.revisions[0]
        first = sync.pull(None, 1, ALICE)
        assert first.items[0].target == linked and first.next_cursor
        assert sync.pull(first.next_cursor, 1, ALICE).items[0].target == target
        assert sync.pull(None, 2, BOB).items == ()
        (root / "plain.md").write_text("# Ordinary wiki page", encoding="utf-8")
        page = root / target.remote_id
        text = page.read_text(encoding="utf-8")
        assert "Калибровка" in text
        page.write_text(text.replace("Use ", "Measure with "), encoding="utf-8")
        assert sync.import_revision(sync.readback(target)) is None
        graph = store.query(d.GraphQuery("research", "calibration"), ALICE)
        assert graph.items[0]["summary_text"].startswith("Measure with ")
        assert [(edge["source_id"], edge["target_id"]) for edge in graph.edges] == [("calibration", "softmax")]
        assert len(sync.pull(None, 10, ALICE).items) == 2
        ingest(store, entity("Concept", "calibration", body="Local comparison."))
        page.write_text(text.replace("Use ", "Edited remotely with "), encoding="utf-8")
        remote = sync.readback(target)
        conflict = sync.import_revision(remote)
        assert conflict.reason == "both_changed"
        assert sync.import_revision(remote) == conflict

    with MarkdownWikiKnowledgeSync(root, store, ALICE) as sync:
        assert sync.conflicts() == (conflict,)
        resolved = sync.resolve_conflict(conflict.conflict_id, prefer="remote", key=d.ActionKey("keep-remote"))
        assert resolved.resolution == "remote"
        assert sync.resolve_conflict(conflict.conflict_id, prefer="remote", key=d.ActionKey("keep-remote")) == resolved
        assert store.query(d.GraphQuery("research", "calibration"), ALICE).items[0]["summary_text"].startswith(
            "Edited remotely with "
        )
        with pytest.raises(ProtocolError, match="relative Markdown"):
            sync.readback(_wiki_target("../outside.md"))
        (root / "linked.md").symlink_to(root / target.remote_id)
        with pytest.raises(ProtocolError, match="symbolic links"):
            sync.readback(_wiki_target("linked.md"))
        assert sync.push(batch, d.ActionKey("export")) == exported


class ConfluenceStub:
    def __init__(self) -> None:
        self.pages: dict[tuple[str, str], ConfluencePage] = {}
        self.writes = []
        self.alter_readback = False
        self.race = False

    def list_pages(self, space: str) -> list[ConfluencePage]:
        return [page for (page_space, _), page in self.pages.items() if page_space == space]

    def get_page(self, space: str, page_id: str) -> ConfluencePage | None:
        return self.pages.get((space, page_id))

    def put_page(
        self, space: str, page_id: str, *, title: str, content: str,
        expected_version: str | None, action_id: str,
    ) -> ConfluencePage:
        current = self.get_page(space, page_id)
        if self.race:
            self.race = False
            self.edit(space, page_id, current.content + "Concurrent edit")
            current = self.get_page(space, page_id)
        if (current.version if current else None) != expected_version:
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Confluence version changed")
        version = str(int(current.version) + 1) if current else "1"
        page = ConfluencePage(page_id, title, version, content + "Altered" if self.alter_readback else content)
        self.pages[space, page_id] = page
        self.writes.append((space, page_id, action_id))
        return page

    def edit(self, space: str, page_id: str, content: str) -> None:
        page = self.pages[space, page_id]
        self.pages[space, page_id] = replace(page, content=content, version=str(int(page.version) + 1))


@pytest.mark.parametrize("connector", ("obsidian", "confluence_kb"))
def test_kb_create_update_and_conflict_replay_in_both_directions(
    connector: str, store: SQLiteKnowledgeStore, tmp_path: Path,
) -> None:
    allow_sync(store)
    ingest(store, entity("Concept", "split-anchor"))
    title = "Калибровка"
    initial = (
        "---\nnamespace_id: research\nentity_id: calibration\ntype_id: Concept\n"
        f"title: {title}\naliases: [calibration]\ndomain_ids: [search]\n---\n"
        "Remote creation with [[split-anchor|the split]]."
    )
    if connector == "obsidian":
        root = tmp_path / "vault"
        root.mkdir()
        target = _wiki_target("calibration.md")
        path = root / target.remote_id

        def open_sync() -> MarkdownWikiKnowledgeSync:
            return MarkdownWikiKnowledgeSync(root, store, ALICE)

        def edit_remote(content: str) -> None:
            path.write_text(content, encoding="utf-8")

        edit_remote(initial)
    else:
        client = ConfluenceStub()
        space = "RESEARCH"
        target = d.PublicationTarget(connector, "31", "research")

        def open_sync() -> ConfluenceKnowledgeSync:
            return ConfluenceKnowledgeSync(client, store, ALICE, space=space)

        def edit_remote(content: str) -> None:
            client.edit(space, target.remote_id, content)

        client.pages[space, target.remote_id] = ConfluencePage(target.remote_id, title, "1", initial)

    graph_query = d.GraphQuery("research", "calibration")
    with open_sync() as sync:
        pulled, = sync.pull(None, 10, ALICE).items
        assert sync.import_revision(pulled) is None
        graph = store.query(graph_query, ALICE)
        assert graph.items[0]["aliases"][0]["alias_text"] == "calibration"
        assert graph.edges[0]["target_id"] == "split-anchor"

        ingest(store, entity("Concept", "calibration", title=title, body="Local update [[split-anchor]]."))
        batch = d.EditorialBatch((sync.export_intent("calibration", target),))
        key = d.ActionKey("publish-update")
        preview, = sync.preview(batch)
        assert preview.status == "update"
        if connector == "confluence_kb":
            sync.approve(batch, key, OWNER)
        published, = sync.push(batch, key).revisions
        assert published.version != pulled.version
        assert published == sync.readback(target)
        assert published.content.endswith("Local update [[split-anchor]].")

        edit_remote(published.content.replace("Local update", "Remote update"))
        assert sync.import_revision(sync.readback(target)) is None
        assert store.query(graph_query, ALICE).items[0]["summary_text"].startswith("Remote update")

        synced = sync.readback(target)
        ingest(store, entity("Concept", "calibration", title=title, body="Concurrent local edit"))
        edit_remote(synced.content.replace("Remote update", "Concurrent remote edit"))
        divergent = sync.readback(target)
        conflict = sync.import_revision(divergent)
        assert conflict.reason == "both_changed"
        assert conflict.base_digest == synced.digest and conflict.remote_digest == divergent.digest
        assert sync.import_revision(divergent) == conflict
        assert store.query(graph_query, ALICE).items[0]["summary_text"] == "Concurrent local edit"
    with open_sync() as sync:
        assert sync.conflicts() == (conflict,)
        assert sync.import_revision(divergent) == conflict


def test_confluence_kb_bidirectional_sync_optimistic_approval_and_conflict(store: SQLiteKnowledgeStore) -> None:
    allow_sync(store)
    ingest(
        store, entity("Concept", "calibration", body="Initial concept"),
        entity("Lesson", "ranking", body="Initial lesson"), problem("SUSPECTED"), problem("PROVEN", evidence="audit"),
    )
    client = ConfluenceStub()
    with ConfluenceKnowledgeSync(client, store, ALICE, space="RESEARCH") as sync:
        targets = {id_: d.PublicationTarget("confluence_kb", name, "research") for id_, name in (
            ("calibration", "101"), ("ranking", "102"), ("leakage", "103"),
        )}
        batch = d.EditorialBatch(tuple(sync.export_intent(id_, target) for id_, target in targets.items()))
        key = d.ActionKey("approve-three")
        preview = sync.preview(batch)
        assert {(row.space, row.target.remote_id, row.status) for row in preview} == {
            ("RESEARCH", "101", "create"), ("RESEARCH", "102", "create"), ("RESEARCH", "103", "create"),
        }
        with pytest.raises(ProtocolError, match="needs owner approval"):
            sync.push(batch, key)
        with pytest.raises(ProtocolError, match="Only an owner"):
            sync.approve(batch, key, ALICE)
        assert client.writes == []
        assert sync.approve(batch, key, OWNER) == preview
        with pytest.raises(ProtocolError) as error:
            sync.push(d.EditorialBatch(batch.intents[:1]), key)
        assert error.value.code == ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH
        receipt = sync.push(batch, key)
        assert len(receipt.revisions) == len(client.writes) == 3
        assert sync.push(batch, key) == receipt and len(client.writes) == 3

        for id_, target in targets.items():
            remote = sync.readback(target)
            assert remote.content is not None
            client.edit("RESEARCH", target.remote_id, remote.content + " addition from Confluence")
            assert sync.import_revision(sync.readback(target)) is None
            page = store.query(d.GraphQuery("research", id_), ALICE)
            row = next(item for item in page.items if item["entity_id"] == id_)
            assert row["summary_text"].endswith(" addition from Confluence")
        assert len(sync.pull(None, 10, ALICE).items) == 3

        ingest(store, entity("Concept", "calibration", body="Store change"))
        target = targets["calibration"]
        update = d.EditorialBatch((sync.export_intent("calibration", target),))
        update_key = d.ActionKey("publish-store-change")
        sync.approve(update, update_key, OWNER)
        client.race = True
        assert sync.push(update, update_key).conflicts == (target,)
        conflict, = sync.conflicts()
        assert conflict.reason == "conflict"
        resolution = sync.resolution_batch(conflict.conflict_id)
        resolution_key = d.ActionKey("resolve-local")
        sync.approve(resolution, resolution_key, OWNER)
        assert sync.resolve_conflict(conflict.conflict_id, prefer="local", key=resolution_key).resolution == "local"
        assert sync.readback(target).content.endswith("Store change")

        client.alter_readback = True
        ingest(store, entity("Concept", "calibration", body="Distorted"))
        update = d.EditorialBatch((sync.export_intent("calibration", target),))
        update_key = d.ActionKey("mismatched-readback")
        sync.approve(update, update_key, OWNER)
        assert sync.push(update, update_key).conflicts == (target,)
        assert {record.reason for record in sync.conflicts()} == {"conflict", "readback_mismatch"}


def test_markdown_new_page_import_and_location_scoped_links(store: SQLiteKnowledgeStore, tmp_path: Path) -> None:
    allow_sync(store)
    root = tmp_path / "vault-one"
    root.mkdir()
    target = _wiki_target("article.md")
    (root / target.remote_id).write_text(
        "---\nnamespace_id: research\nentity_id: newly-imported\ntype_id: Concept\n"
        "title: Ранжирование\naliases: [learning_to_rank]\ndomain_ids: [search]\n---\n"
        "A new page from Obsidian.\n",
        encoding="utf-8",
    )
    watermark = store.watermark("research")
    with MarkdownWikiKnowledgeSync(root, store, ALICE) as wiki:
        page, = wiki.pull(None, 10, ALICE).items
        assert wiki.import_revision(page) is None
        assert wiki.import_revision(page) is None
        assert wiki.export_intent("newly-imported", target).base_version == page.version
        node, = store.query(d.GraphQuery("research", "newly-imported"), ALICE).items
        assert node["current_rev"] == 1 and node["domain_ids"] == ("search",)
        assert page_ids(store.search(d.RetrievalQuery("research", "learning_to_rank"), ALICE)) == ["newly-imported"]
        assert store.watermark("research") == watermark
    with MarkdownWikiKnowledgeSync(tmp_path / "vault-two", store, ALICE) as wiki:
        intent = wiki.export_intent("newly-imported", target)
        assert intent.base_version is None
        assert wiki.push(d.EditorialBatch((intent,)), d.ActionKey("create-other-vault")).conflicts == ()


def test_remote_relabel_cannot_bypass_existing_sync_acl(store: SQLiteKnowledgeStore, tmp_path: Path) -> None:
    allow_sync(store)
    ingest(store, grant("bob", permission="read"), grant("bob", permission="sync"),
           grant("alice", policy="restricted"), grant("alice", policy="restricted", permission="sync"),
           entity("Concept", "private-entity", body="Private observations", acl_policy_id="restricted"))
    target = _wiki_target("private.md")
    root = tmp_path / "vault"
    with MarkdownWikiKnowledgeSync(root, store, ALICE) as wiki:
        intent = wiki.export_intent("private-entity", target)
        wiki.push(d.EditorialBatch((intent,)), d.ActionKey("publish-restricted"))
        assert wiki.pull(None, 1, BOB).items == ()
        path = root / target.remote_id
        path.write_text(path.read_text(encoding="utf-8").replace("entity_id: private-entity", "entity_id: new-public"),
                        encoding="utf-8")
        assert wiki.pull(None, 1, BOB) == d.ChangePage()
        with pytest.raises(ProtocolError) as error:
            wiki.readback(target)
        assert error.value.code == ErrorCode.FORBIDDEN_CAPABILITY


def test_confluence_import_new_proven_problem_requires_accessible_evidence(store: SQLiteKnowledgeStore) -> None:
    allow_sync(store)
    ingest(store, entity("Evidence", "audit-01"), entity("Evidence", "audit-02"),
           entity("Evidence", "hidden-audit", acl_policy_id="private"))
    client = ConfluenceStub()
    content = (
        "---\nnamespace_id: research\nentity_id: new-problem\ntype_id: Problem\ntitle: Regression\n"
        "facts:\n  state: PROVEN\n  resolution_criteria: Protected replay passes\n"
        "  evidence_refs: [audit-01, hidden-audit]\n---\nNew from Confluence"
    )
    client.pages["RESEARCH", "31"] = ConfluencePage("31", "Regression", "1", content)
    target = d.PublicationTarget("confluence_kb", "31", "research")
    watermark = store.watermark("research")
    with ConfluenceKnowledgeSync(client, store, ALICE, space="RESEARCH") as sync:
        with pytest.raises(ProtocolError, match="projected evidence"):
            sync.import_revision(sync.readback(target))
        assert store.proven_problems(d.GraphQuery("research"), ALICE).items == ()
        client.edit("RESEARCH", "31", content.replace("hidden-audit", "audit-02"))
        assert sync.import_revision(sync.readback(target)) is None
        row, = store.proven_problems(d.GraphQuery("research"), ALICE).items
        assert row["payload"]["evidence_refs"] == ("audit-01", "audit-02")
        assert sync.import_revision(sync.readback(target)) is None
        assert store.watermark("research") == watermark


def test_lost_confluence_write_reply_retries_exact_action(store: SQLiteKnowledgeStore) -> None:
    class LostReplyClient(ConfluenceStub):
        lost = True

        def put_page(
            self, space: str, page_id: str, *, title: str, content: str,
            expected_version: str | None, action_id: str,
        ) -> ConfluencePage:
            result = super().put_page(
                space, page_id, title=title, content=content, expected_version=expected_version, action_id=action_id,
            )
            if self.lost:
                self.lost = False
                raise TimeoutError("Lost write response")
            return result

    allow_sync(store)
    ingest(store, entity("Concept", "recover"))
    client = LostReplyClient()
    target = d.PublicationTarget("confluence_kb", "91", "research")
    key = d.ActionKey("lost-write")
    with ConfluenceKnowledgeSync(client, store, ALICE, space="RESEARCH") as sync:
        intent = sync.export_intent("recover", target)
        batch = d.EditorialBatch((intent,))
        sync.approve(batch, key, OWNER)
        with pytest.raises(TimeoutError, match="Lost write"):
            sync.push(batch, key)
    with ConfluenceKnowledgeSync(client, store, ALICE, space="RESEARCH") as sync:
        receipt = sync.push(batch, key)
        assert receipt.revisions == (sync.readback(target),)
        assert len(client.writes) == 1


def test_push_records_malformed_markdown_as_conflict(store: SQLiteKnowledgeStore, tmp_path: Path) -> None:
    allow_sync(store)
    ingest(store, entity("Concept", "calibration"))
    target = _wiki_target("calibration.md")
    page = tmp_path / target.remote_id
    content = "---\nnamespace_id: research\n"
    page.write_text(content, encoding="utf-8")
    with MarkdownWikiKnowledgeSync(tmp_path, store, ALICE) as sync:
        batch = d.EditorialBatch((sync.export_intent("calibration", target),))
        preview, = sync.preview(batch)
        assert preview.status == "conflict" and preview.current_version is None
        key = d.ActionKey("target-exists")
        receipt = sync.push(batch, key)
        conflict, = sync.conflicts()
        assert receipt.conflicts == (target,)
        assert conflict.target == target and conflict.remote_digest is None
        assert sync.push(batch, key) == receipt
        assert page.read_text(encoding="utf-8") == content


def test_local_resolution_rejects_saved_push_after_remote_revert(store: SQLiteKnowledgeStore, tmp_path: Path) -> None:
    allow_sync(store)
    ingest(store, entity("Concept", "calibration", body="Initial"))
    target = _wiki_target("calibration.md")
    page = tmp_path / target.remote_id
    with MarkdownWikiKnowledgeSync(tmp_path, store, ALICE) as sync:
        batch = d.EditorialBatch((sync.export_intent("calibration", target),))
        sync.push(batch, d.ActionKey("initial"))

        ingest(store, entity("Concept", "calibration", body="Local change"))
        remote_content = page.read_text(encoding="utf-8").replace("Initial", "Remote change")
        page.write_text(remote_content, encoding="utf-8")
        conflict = sync.import_revision(sync.readback(target))
        assert conflict is not None
        resolution = sync.resolution_batch(conflict.conflict_id)
        key = d.ActionKey("publish-local")
        assert len(sync.push(resolution, key).revisions) == 1
        page.write_text(remote_content, encoding="utf-8")

        with pytest.raises(ProtocolError, match="Saved publication no longer matches") as error:
            sync.resolve_conflict(conflict.conflict_id, prefer="local", key=key)
        assert error.value.code == ErrorCode.PROTOCOL_REV_CONFLICT
        assert sync.conflicts() == (conflict,)
        assert page.read_text(encoding="utf-8") == remote_content

        fresh_key = d.ActionKey("restore-local")
        resolved = sync.resolve_conflict(conflict.conflict_id, prefer="local", key=fresh_key)
        assert resolved.resolution == "local"
        assert page.read_text(encoding="utf-8").endswith("Local change")
        assert sync.resolve_conflict(conflict.conflict_id, prefer="local", key=fresh_key) == resolved
