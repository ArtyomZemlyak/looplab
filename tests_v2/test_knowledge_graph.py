"""Contract coverage for the SQLite knowledge graph and both KB connectors."""

import sqlite3
from dataclasses import replace

import pytest

from looplab_v2.adapters.knowledge import (
    ConfluenceKnowledgeSync,
    ConfluencePage,
    MarkdownWikiKnowledgeSync,
    SQLiteKnowledgeStore,
)
from looplab_v2.protocol import dto as d
from looplab_v2.protocol.errors import ErrorCode, ProtocolError

ALICE = d.AccessContext("alice", "research")
BOB = d.AccessContext("bob", "research")
OWNER = d.AccessContext("owner", "research", role="owner")


@pytest.fixture
def store(tmp_path):
    with SQLiteKnowledgeStore(tmp_path / "knowledge.sqlite") as db:
        yield db


def ingest(store, *records, namespace="research"):
    expected = store.watermark(namespace)
    events = tuple(d.AuthorityEvent(f"event-{seq}", namespace, "project", "authority", payload, seq=seq)
                   for seq, payload in enumerate(records, expected.last_authority_seq + 1))
    watermark = d.ProjectionWatermark(namespace, expected.last_authority_seq + len(records))
    return store.apply(d.ProjectionBatch(namespace, events, watermark), expected)


def grant(principal="*", *, policy="default", permission="read"):
    return {"acl_grant": {"acl_policy_id": policy, "principal_pattern": principal, "permission": permission}}


def allow_sync(store):
    ingest(store, *(grant("alice", permission=permission) for permission in ("read", "write", "sync")))


def entity(kind, entity_id, *, title=None, body="", payload=None, **extra):
    return {"entity": {"type_id": kind, "entity_id": entity_id, "canonical_title": title or entity_id,
                       "summary_text": body, "payload": payload or {}, **extra}}


def problem(state, *, evidence=None, criteria_met=False):
    return {
        **entity("Problem", "leakage", title="Leakage", payload={
            "state": state, "resolution_criteria": "Protected replay finds no overlap", "question_ids": ["review"],
        }),
        "evidence_ref": evidence, "criteria_met": criteria_met,
    }


def page_ids(page):
    return [row["entity_id"] for row in page.items]


def test_cross_domain_concept_join_returns_experiments_lessons_and_scopes(store):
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


def test_problem_lifecycle_occurrences_and_bidirectional_questions(store):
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


def test_dynamic_type_and_edge_registry_and_dependency_cycle(store):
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
        assert len(tables) == 23
        assert all("CHECK" not in sql.upper() for _, sql in tables if sql)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_two_axis_lessons_keep_validated_direction_separate(store):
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


def test_unicode_search_and_pre_retrieval_acl_no_score_count_or_neighbor_leak(store):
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


def test_watermark_rejects_regression_stale_writer_and_rolls_back_whole_batch(store):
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


def _wiki_target(name):
    return d.PublicationTarget("obsidian", name, "research")


def test_markdown_roundtrip_wikilink_conflict_and_durable_resolution(store, tmp_path):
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
    def __init__(self):
        self.pages: dict[tuple[str, str], ConfluencePage] = {}
        self.writes = []
        self.alter_readback = False
        self.race = False

    def list_pages(self, space):
        return [page for (page_space, _), page in self.pages.items() if page_space == space]

    def get_page(self, space, page_id):
        return self.pages.get((space, page_id))

    def put_page(self, space, page_id, *, title, content, expected_version, action_id):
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

    def edit(self, space, page_id, content):
        page = self.pages[space, page_id]
        self.pages[space, page_id] = replace(page, content=content, version=str(int(page.version) + 1))


def test_confluence_kb_bidirectional_sync_optimistic_approval_and_conflict(store):
    allow_sync(store)
    ingest(store, entity("Concept", "calibration", body="Initial concept"),
           entity("Lesson", "ranking", body="Initial lesson"), problem("SUSPECTED"), problem("PROVEN", evidence="audit"))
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
            client.edit("RESEARCH", target.remote_id, remote.content + " addition from Confluence")
            assert sync.import_revision(sync.readback(target)) is None
            row = next(item for item in store.query(d.GraphQuery("research", id_), ALICE).items if item["entity_id"] == id_)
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


def test_markdown_new_page_import_and_location_scoped_links(store, tmp_path):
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


def test_remote_relabel_cannot_bypass_existing_sync_acl(store, tmp_path):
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


def test_confluence_import_new_proven_problem_requires_accessible_evidence(store):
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


def test_lost_confluence_write_reply_retries_exact_action(store):
    class LostReplyClient(ConfluenceStub):
        lost = True

        def put_page(self, *args, **kwargs):
            result = super().put_page(*args, **kwargs)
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
